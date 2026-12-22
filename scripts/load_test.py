#!/usr/bin/env python3
"""Async load-test harness for NEXUS SSE fan-out and signed Intercom webhooks.

Supports testing a live deployment via --base-url or running directly against
the FastAPI ASGI app via --in-process for fast local and CI verification.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import datetime
import hashlib
import hmac
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def sign_intercom_payload(body: bytes, secret: str) -> str:
    """Compute the Intercom X-Hub-Signature-256 HMAC header value."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def build_intercom_webhook_payload(ticket_id: str, index: int) -> bytes:
    """Build a valid Intercom webhook payload accepted by POST /webhook/intercom."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    payload = {
        "topic": "conversation.user.created",
        "data": {
            "item": {
                "id": ticket_id,
                "user": {
                    "email": f"loadtest-{index}@example.org",
                },
                "conversation_message": {
                    "body": f"Load test escalation #{index}: checkout error check",
                },
                "created_at": now_iso,
                "priority": "normal",
                "tags": {"tags": [{"name": "load-test"}]},
            }
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def compute_percentile(values: list[float], percentile: float) -> float:
    """Return the interpolated percentile (0..100) for a list of numeric values."""
    if not values:
        return 0.0
    if percentile <= 0:
        return round(min(values), 3)
    if percentile >= 100:
        return round(max(values), 3)

    ordered = sorted(values)
    rank = (len(ordered) - 1) * (percentile / 100.0)
    low_index = math.floor(rank)
    high_index = math.ceil(rank)
    if low_index == high_index:
        return round(ordered[low_index], 3)
    weight = rank - low_index
    interpolated = ordered[low_index] + (ordered[high_index] - ordered[low_index]) * weight
    return round(interpolated, 3)


def summarize_latencies(latencies_ms: list[float]) -> dict[str, float]:
    """Compute summary latency metrics in milliseconds."""
    if not latencies_ms:
        return {
            "min_ms": 0.0,
            "mean_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
        }
    return {
        "min_ms": round(min(latencies_ms), 3),
        "mean_ms": round(sum(latencies_ms) / len(latencies_ms), 3),
        "p50_ms": compute_percentile(latencies_ms, 50),
        "p95_ms": compute_percentile(latencies_ms, 95),
        "p99_ms": compute_percentile(latencies_ms, 99),
        "max_ms": round(max(latencies_ms), 3),
    }


def format_cookie_header(session_cookie: str | None) -> str | None:
    """Normalize a session cookie CLI value into a Cookie header string."""
    if not session_cookie:
        return None
    cleaned = session_cookie.strip()
    if not cleaned:
        return None
    if "=" in cleaned:
        return cleaned
    return f"__Secure-nexus_session={cleaned}"


class _ASGIResponseStream(httpx.AsyncByteStream):
    """Streaming byte adapter that feeds ASGI http.response.body chunks live."""

    def __init__(
        self,
        chunks: asyncio.Queue[bytes | Exception | None],
        disconnect_event: asyncio.Event,
        task: asyncio.Task[Any],
        response_done: asyncio.Event,
    ) -> None:
        self._chunks = chunks
        self._disconnect_event = disconnect_event
        self._task = task
        self._response_done = response_done
        self._closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            while True:
                item = await self._chunks.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                if item:
                    yield item
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._disconnect_event.set()
        if not self._response_done.is_set() and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """ASGI transport supporting concurrent live SSE streams in-process."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._background_tasks: set[asyncio.Task[Any]] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        raw_headers = [
            (key.lower(), value) for key, value in request.headers.raw
        ]
        host = request.url.host or "testserver"
        port = request.url.port or (443 if request.url.scheme == "https" else 80)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?", 1)[0],
            "query_string": request.url.query,
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": (host, port),
            "state": {},
        }

        loop = asyncio.get_running_loop()
        started: asyncio.Future[tuple[int, list[tuple[bytes, bytes]]]] = loop.create_future()
        chunks: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        disconnect_event = asyncio.Event()
        response_done = asyncio.Event()
        request_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            msg_type = message["type"]
            if msg_type == "http.response.start":
                if not started.done():
                    started.set_result(
                        (int(message["status"]), list(message.get("headers", [])))
                    )
            elif msg_type == "http.response.body":
                chunk = bytes(message.get("body", b""))
                if chunk:
                    await chunks.put(chunk)
                if not message.get("more_body", False):
                    response_done.set()
                    await chunks.put(None)

        async def run_asgi() -> None:
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not started.done():
                    started.set_exception(exc)
                else:
                    await chunks.put(exc)
            finally:
                if not response_done.is_set():
                    response_done.set()
                    await chunks.put(None)

        task = asyncio.create_task(run_asgi())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        status_code, response_headers = await started
        stream = _ASGIResponseStream(chunks, disconnect_event, task, response_done)
        return httpx.Response(
            status_code=status_code,
            headers=response_headers,
            stream=stream,
            request=request,
        )

    async def aclose(self) -> None:
        if not self._background_tasks:
            return
        pending = list(self._background_tasks)
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._background_tasks.clear()


@dataclass
class SSEMetrics:
    requested_clients: int = 0
    connections_succeeded: int = 0
    connection_errors: int = 0
    events_received: int = 0
    comments_received: int = 0
    error_samples: list[str] = field(default_factory=list)

    def record_error(self, message: str) -> None:
        self.connection_errors += 1
        if len(self.error_samples) < 10:
            self.error_samples.append(message)


@dataclass
class WebhookMetrics:
    target_requests: int = 0
    sent_requests: int = 0
    succeeded: int = 0
    failed: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    latencies_ms: list[float] = field(default_factory=list)
    error_samples: list[str] = field(default_factory=list)

    def record_status(self, status_code: int, latency_ms: float) -> None:
        key = str(status_code)
        self.status_counts[key] = self.status_counts.get(key, 0) + 1
        self.latencies_ms.append(latency_ms)
        if 200 <= status_code < 300:
            self.succeeded += 1
        else:
            self.failed += 1

    def record_exception(self, message: str, latency_ms: float) -> None:
        self.failed += 1
        self.latencies_ms.append(latency_ms)
        if len(self.error_samples) < 10:
            self.error_samples.append(message)


async def _run_sse_client(
    client: httpx.AsyncClient,
    client_index: int,
    stop_event: asyncio.Event,
    ready_event: asyncio.Event,
    metrics: SSEMetrics,
    headers: dict[str, str],
) -> None:
    try:
        async with client.stream("GET", "/stream", headers=headers) as response:
            if response.status_code != 200:
                metrics.record_error(
                    f"client={client_index} unexpected status={response.status_code}"
                )
                ready_event.set()
                return

            metrics.connections_succeeded += 1
            line_iter = response.aiter_lines()
            first_seen = False

            while not stop_event.is_set():
                get_line = asyncio.create_task(line_iter.__anext__())
                wait_stop = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    {get_line, wait_stop},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

                if wait_stop in done:
                    break

                try:
                    line = get_line.result()
                except StopAsyncIteration:
                    break

                if line.startswith(":"):
                    metrics.comments_received += 1
                    if not first_seen:
                        first_seen = True
                        ready_event.set()
                elif line.startswith("data:"):
                    metrics.events_received += 1
                    if not first_seen:
                        first_seen = True
                        ready_event.set()

            if not first_seen:
                ready_event.set()
    except asyncio.CancelledError:
        ready_event.set()
        raise
    except Exception as exc:
        metrics.record_error(f"client={client_index} error={type(exc).__name__}: {exc}")
        ready_event.set()


async def _run_webhook_driver(
    client: httpx.AsyncClient,
    *,
    webhooks_per_minute: float,
    duration_seconds: float,
    webhook_secret: str,
    headers: dict[str, str],
    metrics: WebhookMetrics,
    run_id: str,
) -> None:
    if webhooks_per_minute <= 0 or duration_seconds <= 0:
        return

    total_webhooks = max(1, int(round(webhooks_per_minute * (duration_seconds / 60.0))))
    metrics.target_requests = total_webhooks
    interval_seconds = 60.0 / webhooks_per_minute
    start_time = time.perf_counter()

    for index in range(total_webhooks):
        scheduled_at = start_time + index * interval_seconds
        sleep_for = scheduled_at - time.perf_counter()
        if sleep_for > 0:
            await asyncio.sleep(sleep_for)

        ticket_id = f"loadtest_{run_id}_{index}"
        body = build_intercom_webhook_payload(ticket_id, index)
        req_headers = {
            **headers,
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_intercom_payload(body, webhook_secret),
        }

        metrics.sent_requests += 1
        req_start = time.perf_counter()
        try:
            response = await client.post("/webhook/intercom", content=body, headers=req_headers)
            latency_ms = (time.perf_counter() - req_start) * 1000.0
            metrics.record_status(response.status_code, latency_ms)
            if response.status_code >= 400 and len(metrics.error_samples) < 10:
                metrics.error_samples.append(
                    f"webhook={index} status={response.status_code} body={response.text[:160]}"
                )
        except Exception as exc:
            latency_ms = (time.perf_counter() - req_start) * 1000.0
            metrics.record_exception(
                f"webhook={index} error={type(exc).__name__}: {exc}",
                latency_ms,
            )


def evaluate_thresholds(
    report: dict[str, Any],
    *,
    max_p95_ms: float,
    max_error_rate: float,
) -> tuple[bool, list[str]]:
    """Evaluate load-test metrics against configured latency and error thresholds."""
    failures: list[str] = []
    error_rate = float(report["summary"]["overall_error_rate"])
    webhook_p95 = float(report["webhooks"]["latency"]["p95_ms"])

    if error_rate > max_error_rate:
        failures.append(
            f"overall_error_rate {error_rate:.4f} exceeded max_error_rate {max_error_rate:.4f}"
        )
    if report["webhooks"]["sent_requests"] > 0 and webhook_p95 > max_p95_ms:
        failures.append(
            f"webhook p95 latency {webhook_p95:.2f}ms exceeded max_p95_ms {max_p95_ms:.2f}ms"
        )
    if (
        report["sse"]["requested_clients"] > 0
        and report["sse"]["connections_succeeded"] == 0
    ):
        failures.append("no SSE clients connected successfully")

    return (len(failures) == 0, failures)


async def run_load_test(
    *,
    base_url: str | None = None,
    in_process: bool = False,
    app: Any | None = None,
    sse_clients: int = 50,
    webhooks_per_minute: float = 10.0,
    duration_seconds: float = 60.0,
    webhook_secret: str = "demo_secret",
    session_cookie: str | None = None,
    host: str | None = None,
    max_p95_ms: float = 1000.0,
    max_error_rate: float = 0.01,
    drain_seconds: float = 0.25,
) -> dict[str, Any]:
    """Execute concurrent SSE connections and paced signed webhooks and return a report."""
    if not in_process and not base_url:
        raise ValueError("Specify either --base-url or --in-process")

    base_headers: dict[str, str] = {}
    if host:
        base_headers["Host"] = host
    cookie_header = format_cookie_header(session_cookie)
    if cookie_header:
        base_headers["Cookie"] = cookie_header

    transport: httpx.AsyncBaseTransport | None = None
    target_url = base_url or "http://testserver"
    if in_process:
        if app is None:
            from db.session import init_db
            from main import create_app
            from tenants.service import ensure_default_tenant

            init_db()
            ensure_default_tenant()
            app = create_app()
        transport = StreamingASGITransport(app)
        target_url = "http://testserver"

    sse_metrics = SSEMetrics(requested_clients=sse_clients)
    webhook_metrics = WebhookMetrics()
    run_id = uuid.uuid4().hex[:8]
    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    wall_start = time.perf_counter()

    limits = httpx.Limits(
        max_connections=max(100, sse_clients + 20),
        max_keepalive_connections=max(50, sse_clients + 10),
    )
    timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)

    async with AsyncExitStack() as stack:
        if in_process and app is not None and hasattr(app, "router"):
            await stack.enter_async_context(app.router.lifespan_context(app))
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=target_url,
                transport=transport,
                limits=limits,
                timeout=timeout,
            )
        )
        stop_event = asyncio.Event()
        ready_events = [asyncio.Event() for _ in range(sse_clients)]
        sse_tasks = [
            asyncio.create_task(
                _run_sse_client(
                    client,
                    idx,
                    stop_event,
                    ready_events[idx],
                    sse_metrics,
                    base_headers,
                )
            )
            for idx in range(sse_clients)
        ]

        if ready_events:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(evt.wait() for evt in ready_events)),
                    timeout=min(10.0, max(2.0, duration_seconds)),
                )
            except asyncio.TimeoutError:
                pass

        webhook_task = asyncio.create_task(
            _run_webhook_driver(
                client,
                webhooks_per_minute=webhooks_per_minute,
                duration_seconds=duration_seconds,
                webhook_secret=webhook_secret,
                headers=base_headers,
                metrics=webhook_metrics,
                run_id=run_id,
            )
        )

        # Hold streams open for the full configured duration and wait for webhooks.
        elapsed_so_far = time.perf_counter() - wall_start
        remaining = max(0.0, duration_seconds - elapsed_so_far)
        await asyncio.gather(webhook_task, asyncio.sleep(remaining))

        if drain_seconds > 0:
            await asyncio.sleep(drain_seconds)

        stop_event.set()
        if sse_tasks:
            await asyncio.gather(*sse_tasks, return_exceptions=True)

    elapsed_seconds = round(time.perf_counter() - wall_start, 3)
    total_operations = sse_metrics.requested_clients + webhook_metrics.sent_requests
    total_errors = sse_metrics.connection_errors + webhook_metrics.failed
    overall_error_rate = (
        round(total_errors / total_operations, 6) if total_operations > 0 else 0.0
    )

    report: dict[str, Any] = {
        "mode": "in_process" if in_process else "remote",
        "target": target_url,
        "host_header": host,
        "started_at": started_at,
        "elapsed_seconds": elapsed_seconds,
        "config": {
            "sse_clients": sse_clients,
            "webhooks_per_minute": webhooks_per_minute,
            "duration_seconds": duration_seconds,
            "max_p95_ms": max_p95_ms,
            "max_error_rate": max_error_rate,
        },
        "sse": {
            "requested_clients": sse_metrics.requested_clients,
            "connections_succeeded": sse_metrics.connections_succeeded,
            "connection_errors": sse_metrics.connection_errors,
            "events_received": sse_metrics.events_received,
            "comments_received": sse_metrics.comments_received,
            "error_samples": sse_metrics.error_samples,
        },
        "webhooks": {
            "target_requests": webhook_metrics.target_requests,
            "sent_requests": webhook_metrics.sent_requests,
            "succeeded": webhook_metrics.succeeded,
            "failed": webhook_metrics.failed,
            "status_counts": webhook_metrics.status_counts,
            "latency": summarize_latencies(webhook_metrics.latencies_ms),
            "error_samples": webhook_metrics.error_samples,
        },
        "summary": {
            "total_operations": total_operations,
            "total_errors": total_errors,
            "overall_error_rate": overall_error_rate,
        },
    }

    passed, failures = evaluate_thresholds(
        report,
        max_p95_ms=max_p95_ms,
        max_error_rate=max_error_rate,
    )
    report["passed"] = passed
    report["failures"] = failures
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="NEXUS async load test for concurrent SSE streams and signed Intercom webhooks."
    )
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--base-url",
        help="Target NEXUS base URL, for example https://pilot.example.org",
    )
    target_group.add_argument(
        "--in-process",
        action="store_true",
        help="Run directly against the local FastAPI ASGI app without external network.",
    )
    parser.add_argument(
        "--sse-clients",
        type=int,
        default=50,
        help="Number of concurrent /stream SSE clients (default: 50).",
    )
    parser.add_argument(
        "--webhooks-per-minute",
        type=float,
        default=10.0,
        help="Target signed Intercom webhooks per minute (default: 10).",
    )
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=60.0,
        help="Total load test duration in seconds (default: 60).",
    )
    parser.add_argument(
        "--webhook-secret",
        default=os.environ.get("INTERCOM_WEBHOOK_SECRET", "demo_secret"),
        help="HMAC-SHA256 secret for X-Hub-Signature-256 (default: INTERCOM_WEBHOOK_SECRET or demo_secret).",
    )
    parser.add_argument(
        "--session-cookie",
        default=None,
        help="Optional session cookie (raw token or name=value) for authenticated /stream connections.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Optional Host header override for tenant routing.",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=1000.0,
        help="Maximum allowed webhook p95 latency in milliseconds (default: 1000).",
    )
    parser.add_argument(
        "--max-error-rate",
        type=float,
        default=0.01,
        help="Maximum allowed overall error rate between 0.0 and 1.0 (default: 0.01).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(
        run_load_test(
            base_url=args.base_url,
            in_process=args.in_process,
            sse_clients=args.sse_clients,
            webhooks_per_minute=args.webhooks_per_minute,
            duration_seconds=args.duration_seconds,
            webhook_secret=args.webhook_secret,
            session_cookie=args.session_cookie,
            host=args.host,
            max_p95_ms=args.max_p95_ms,
            max_error_rate=args.max_error_rate,
        )
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
