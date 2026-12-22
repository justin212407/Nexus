"""Broadcast live SSE events strictly scoped to each tenant workspace."""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from api.history import dashboard_auth_required, require_dashboard_session
from auth.sessions import AuthenticatedSession
from tenants.context import get_current_tenant
from tenants.errors import TenantError
from tenants.quotas import DEFAULT_MAX_SSE_CONNECTIONS, get_tenant_quota_limits

logger = logging.getLogger("nexus.stream")

router = APIRouter()
subscribers_by_tenant: dict[str, set[asyncio.Queue]] = {}
# Backwards-compatible alias referencing the tenant-keyed subscriber registry.
_subscribers = subscribers_by_tenant


def _resolve_tenant_id(tenant_id: str | None = None) -> str | None:
    if tenant_id is not None:
        cleaned = tenant_id.strip()
        return cleaned or None
    current = get_current_tenant()
    if current is not None and current.tenant_id:
        return current.tenant_id
    return None


def _release_queue(tenant_id: str, queue: asyncio.Queue) -> None:
    """Idempotently remove a subscriber queue from its tenant bucket."""
    tenant_bucket = subscribers_by_tenant.get(tenant_id)
    if tenant_bucket is not None:
        tenant_bucket.discard(queue)
        if not tenant_bucket:
            subscribers_by_tenant.pop(tenant_id, None)


class _TrackedSSEStream:
    """Async iterator wrapper that guarantees slot release even if closed before iteration."""

    def __init__(
        self,
        tenant_id: str,
        queue: asyncio.Queue,
        generator: AsyncGenerator[str, None],
    ) -> None:
        self._tenant_id = tenant_id
        self._queue = queue
        self._generator = generator
        self._closed = False

    def __aiter__(self) -> _TrackedSSEStream:
        return self

    async def __anext__(self) -> str:
        if self._closed:
            raise StopAsyncIteration
        try:
            return await self._generator.__anext__()
        except BaseException:
            self._release()
            raise

    async def aclose(self) -> None:
        self._closed = True
        try:
            await self._generator.aclose()
        finally:
            self._release()

    def _release(self) -> None:
        _release_queue(self._tenant_id, self._queue)


async def broadcast(event: dict, *, tenant_id: str | None = None) -> int:
    """Publish an SSE event exclusively to subscribers of the resolved tenant."""
    if "event" not in event or "ticket_id" not in event:
        raise ValueError("Events require event and ticket_id fields")

    resolved_tenant_id = _resolve_tenant_id(tenant_id)
    if not resolved_tenant_id:
        logger.warning(
            "sse_broadcast_dropped_missing_tenant event=%s ticket_id=%s",
            event.get("event"),
            event.get("ticket_id"),
        )
        return 0

    queues = tuple(subscribers_by_tenant.get(resolved_tenant_id, ()))
    if not queues:
        return 0

    payload = {**event, "tenant_id": resolved_tenant_id}
    delivered = 0
    for queue in queues:
        if queue.full():
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(
                {
                    "event": "sync_required",
                    "ticket_id": event["ticket_id"],
                    "tenant_id": resolved_tenant_id,
                }
            )
        queue.put_nowait(payload)
        delivered += 1
    return delivered


async def event_generator(
    tenant_id: str | None = None,
    *,
    queue: asyncio.Queue | None = None,
    pre_registered: bool = False,
) -> AsyncGenerator[str, None]:
    """Yield SSE frames exclusively for a single tenant's event queue."""
    resolved_tenant_id = _resolve_tenant_id(tenant_id)
    if not resolved_tenant_id:
        raise ValueError("Tenant context is required for SSE stream")

    active_queue = queue if queue is not None else asyncio.Queue(maxsize=128)
    if not pre_registered:
        bucket = subscribers_by_tenant.setdefault(resolved_tenant_id, set())
        bucket.add(active_queue)
    try:
        yield ": connected\n\n"
        while True:
            try:
                event = await asyncio.wait_for(active_queue.get(), timeout=15)
                yield f"data: {json.dumps(event)}\n\n"
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        _release_queue(resolved_tenant_id, active_queue)


def active_sse_connection_count(tenant_id: str) -> int:
    """Return the number of active SSE connections for a single tenant."""
    return len(subscribers_by_tenant.get(tenant_id, ()))


@router.get("/stream")
async def stream(
    session: AuthenticatedSession | None = Depends(require_dashboard_session),
):
    resolved_tenant_id: str | None = None
    if isinstance(session, AuthenticatedSession):
        resolved_tenant_id = session.tenant_id
    else:
        resolved_tenant_id = _resolve_tenant_id()

    if not resolved_tenant_id:
        raise HTTPException(
            status_code=401 if dashboard_auth_required() else 404,
            detail="Authentication required"
            if dashboard_auth_required()
            else "Tenant not found",
        )

    try:
        max_connections = get_tenant_quota_limits(
            resolved_tenant_id
        ).max_sse_connections
    except TenantError:
        max_connections = DEFAULT_MAX_SSE_CONNECTIONS

    # Reserve SSE capacity synchronously BEFORE returning StreamingResponse so
    # concurrent connections cannot race past max_sse_connections.
    bucket = subscribers_by_tenant.setdefault(resolved_tenant_id, set())
    if len(bucket) >= max_connections:
        if not bucket:
            subscribers_by_tenant.pop(resolved_tenant_id, None)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Maximum concurrent SSE connections exceeded "
                f"({max_connections}) for this tenant"
            ),
            headers={"Retry-After": "30"},
        )

    queue: asyncio.Queue = asyncio.Queue(maxsize=128)
    bucket.add(queue)
    inner_gen = event_generator(
        tenant_id=resolved_tenant_id,
        queue=queue,
        pre_registered=True,
    )
    tracked_stream = _TrackedSSEStream(resolved_tenant_id, queue, inner_gen)
    response = StreamingResponse(
        tracked_stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    # Guarantee slot release even if the response is dropped/GC'd without iterating.
    weakref.finalize(response, _release_queue, resolved_tenant_id, queue)
    return response
