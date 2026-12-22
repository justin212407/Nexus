"""Pluggable SSE event bus with in-memory default and opt-in Redis pub/sub adapter.

Default runtime stays on InMemoryEventBus ($0 single-worker deployment per ADR 0008).
RedisPubSubEventBus is opt-in via SSE_BUS_BACKEND=redis and REDIS_URL once an
ADR 0012 capacity trigger is reached (multiple app instances or separate worker).
"""

from __future__ import annotations

import asyncio
from collections import deque
import importlib
import json
import logging
import os
from typing import Any, Callable, Protocol, runtime_checkable

from tenants.errors import TenantNotFoundError
from tenants.slugs import validate_tenant_id

logger = logging.getLogger("nexus.event_bus")

SSE_BUS_BACKEND_ENV = "SSE_BUS_BACKEND"
REDIS_URL_ENV = "REDIS_URL"
DEFAULT_SSE_BUS_BACKEND = "memory"
REDIS_CHANNEL_PREFIX = "nexus:sse:tenant:"

_ADR_0012_GUIDANCE = (
    "Per ADR 0012 (docs/deploy/decisions/0012-scaling-path-redis-worker-postgres.md), "
    "single-worker deployments should keep SSE_BUS_BACKEND=memory ($0 default). "
    "Only enable SSE_BUS_BACKEND=redis after a measured capacity trigger, install the "
    "optional 'redis' Python package (pip install redis), and configure REDIS_URL."
)


def validate_sse_tenant_id(tenant_id: str) -> str:
    """Strictly validate tenant_id before constructing a tenant SSE channel name.

    Rejects colons, Redis glob wildcards (*, ?, [, ]), whitespace, newlines,
    path separators, and empty values so one tenant can never subscribe to or
    publish into another tenant's Redis channel.
    """
    try:
        return validate_tenant_id(tenant_id)
    except TenantNotFoundError as exc:
        raise ValueError(f"Invalid tenant_id for SSE channel: {tenant_id!r}") from exc


def validate_sse_event(event: dict[str, Any]) -> None:
    """Validate that an SSE event payload includes required routing fields."""
    if not isinstance(event, dict) or "event" not in event or "ticket_id" not in event:
        raise ValueError("Events require event and ticket_id fields")


def deliver_to_local_queues(
    subscribers_by_tenant: dict[str, set[asyncio.Queue]],
    tenant_id: str,
    event: dict[str, Any],
) -> int:
    """Deliver an event to every local asyncio.Queue subscribed to tenant_id.

    Preserves backpressure protection: if a subscriber queue is full, drain it,
    enqueue a 'sync_required' notification, and then enqueue the latest event.
    """
    queues = tuple(subscribers_by_tenant.get(tenant_id, ()))
    if not queues:
        return 0

    payload = {**event, "tenant_id": tenant_id}
    delivered = 0
    for queue in queues:
        if queue.full():
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(
                {
                    "event": "sync_required",
                    "ticket_id": event["ticket_id"],
                    "tenant_id": tenant_id,
                }
            )
        queue.put_nowait(payload)
        delivered += 1
    return delivered


@runtime_checkable
class SSEEventBus(Protocol):
    """Protocol for tenant-scoped SSE fan-out backends."""

    async def publish(self, tenant_id: str, event: dict[str, Any]) -> int:
        """Publish an event to subscribers of tenant_id."""
        ...

    def subscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        """Synchronously register a local subscriber queue for tenant_id."""
        ...

    def unsubscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        """Synchronously and idempotently remove a subscriber queue for tenant_id."""
        ...

    def active_count(self, tenant_id: str) -> int:
        """Return the number of active local SSE subscribers for tenant_id."""
        ...

    async def close(self) -> None:
        """Release any background tasks or external broker resources."""
        ...


class InMemoryEventBus:
    """Default single-process SSE event bus ($0, zero external dependencies)."""

    def __init__(
        self,
        subscribers: dict[str, set[asyncio.Queue]] | None = None,
    ) -> None:
        self.subscribers_by_tenant: dict[str, set[asyncio.Queue]] = (
            subscribers if subscribers is not None else {}
        )

    async def publish(self, tenant_id: str, event: dict[str, Any]) -> int:
        validate_sse_event(event)
        return deliver_to_local_queues(self.subscribers_by_tenant, tenant_id, event)

    def subscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        bucket = self.subscribers_by_tenant.setdefault(tenant_id, set())
        bucket.add(queue)

    def unsubscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        tenant_bucket = self.subscribers_by_tenant.get(tenant_id)
        if tenant_bucket is not None:
            tenant_bucket.discard(queue)
            if not tenant_bucket:
                self.subscribers_by_tenant.pop(tenant_id, None)

    def active_count(self, tenant_id: str) -> int:
        return len(self.subscribers_by_tenant.get(tenant_id, ()))

    async def close(self) -> None:
        return None


def _build_default_redis_client(redis_url: str) -> Any:
    """Lazily import redis.asyncio and construct a client without a hard dependency."""
    try:
        redis_asyncio = importlib.import_module("redis.asyncio")
    except ImportError as exc:
        raise RuntimeError(
            "SSE_BUS_BACKEND=redis requires the optional 'redis' package "
            "(redis.asyncio could not be imported). " + _ADR_0012_GUIDANCE
        ) from exc
    return redis_asyncio.from_url(redis_url, decode_responses=True)


class RedisPubSubEventBus:
    """Opt-in Redis pub/sub SSE fan-out adapter for multi-instance deployments.

    Each tenant is strictly isolated on its own Redis channel:
    ``nexus:sse:tenant:{tenant_id}``.
    Local ``publish()`` writes a JSON envelope ``{"tenant_id": ..., "event": ...}``
    to Redis, and each instance's listener fans out received messages strictly
    to local queues belonging to that tenant.
    """

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        redis_client: Any | None = None,
        redis_client_factory: Callable[[str], Any] | None = None,
        subscribers: dict[str, set[asyncio.Queue]] | None = None,
        channel_prefix: str = REDIS_CHANNEL_PREFIX,
        poll_interval: float = 0.05,
    ) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        if not channel_prefix or not channel_prefix.endswith(":"):
            raise ValueError("channel_prefix must be non-empty and end with ':'")

        self._owns_client = False
        if redis_client is not None:
            self._redis = redis_client
        else:
            resolved_url = (
                redis_url
                if redis_url is not None
                else os.environ.get(REDIS_URL_ENV, "")
            ).strip()
            if not resolved_url:
                raise RuntimeError(
                    "SSE_BUS_BACKEND=redis requires REDIS_URL to be configured. "
                    + _ADR_0012_GUIDANCE
                )
            if redis_client_factory is not None:
                self._redis = redis_client_factory(resolved_url)
            else:
                self._redis = _build_default_redis_client(resolved_url)
                self._owns_client = True

        self.subscribers_by_tenant: dict[str, set[asyncio.Queue]] = (
            subscribers if subscribers is not None else {}
        )
        self._channel_prefix = channel_prefix
        self._poll_interval = poll_interval
        self._pubsub: Any | None = None
        self._pubsub_lock: asyncio.Lock | None = None
        self._wake_event: asyncio.Event | None = None
        self._pending_ops: deque[tuple[str, str]] = deque()
        self._subscribed_channels: set[str] = set()
        self._listener_task: asyncio.Task[None] | None = None
        self._closed = False

    def channel_for_tenant(self, tenant_id: str) -> str:
        """Build the strictly namespaced Redis channel for a validated tenant_id."""
        validated = validate_sse_tenant_id(tenant_id)
        return f"{self._channel_prefix}{validated}"

    def _get_lock(self) -> asyncio.Lock:
        if self._pubsub_lock is None:
            self._pubsub_lock = asyncio.Lock()
        return self._pubsub_lock

    def _get_wake_event(self) -> asyncio.Event:
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        return self._wake_event

    def _signal_wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def _ensure_listener_started(self) -> None:
        if self._closed:
            return
        if self._listener_task is not None and not self._listener_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._get_lock()
        self._get_wake_event()
        self._listener_task = loop.create_task(
            self._listen_loop(),
            name="nexus-sse-redis-listener",
        )

    def subscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        channel = self.channel_for_tenant(tenant_id)
        bucket = self.subscribers_by_tenant.setdefault(tenant_id, set())
        was_empty = len(bucket) == 0
        bucket.add(queue)
        if was_empty or channel not in self._subscribed_channels:
            self._pending_ops.append(("subscribe", channel))
            self._signal_wake()
        self._ensure_listener_started()

    def unsubscribe(self, tenant_id: str, queue: asyncio.Queue) -> None:
        tenant_bucket = self.subscribers_by_tenant.get(tenant_id)
        if tenant_bucket is not None:
            tenant_bucket.discard(queue)
            if not tenant_bucket:
                self.subscribers_by_tenant.pop(tenant_id, None)
                try:
                    channel = self.channel_for_tenant(tenant_id)
                except ValueError:
                    return
                self._pending_ops.append(("unsubscribe", channel))
                self._signal_wake()

    def active_count(self, tenant_id: str) -> int:
        return len(self.subscribers_by_tenant.get(tenant_id, ()))

    async def publish(self, tenant_id: str, event: dict[str, Any]) -> int:
        validate_sse_event(event)
        channel = self.channel_for_tenant(tenant_id)
        envelope = json.dumps(
            {
                "tenant_id": tenant_id,
                "event": {**event, "tenant_id": tenant_id},
            },
            separators=(",", ":"),
        )
        delivered = await self._redis.publish(channel, envelope)
        return int(delivered or 0)

    async def sync_subscriptions(self) -> None:
        """Ensure the background listener is running and pending Redis ops are applied."""
        if self._closed:
            return
        self._ensure_listener_started()
        await self._apply_pending_ops()

    async def _apply_pending_ops(self) -> None:
        if not self._pending_ops:
            return
        async with self._get_lock():
            if not self._pending_ops:
                return
            if self._pubsub is None:
                self._pubsub = self._redis.pubsub()

            while self._pending_ops:
                op, channel = self._pending_ops.popleft()
                tenant_id = channel[len(self._channel_prefix) :]
                has_local = bool(self.subscribers_by_tenant.get(tenant_id))
                if op == "subscribe":
                    if has_local and channel not in self._subscribed_channels:
                        await self._pubsub.subscribe(channel)
                        self._subscribed_channels.add(channel)
                elif op == "unsubscribe":
                    if not has_local and channel in self._subscribed_channels:
                        await self._pubsub.unsubscribe(channel)
                        self._subscribed_channels.discard(channel)

    def _handle_raw_message(self, raw_message: Any) -> int:
        """Validate a Redis pub/sub message and fan out strictly to its tenant."""
        if not isinstance(raw_message, dict):
            logger.warning("sse_redis_dropped_non_dict_message type=%s", type(raw_message).__name__)
            return 0

        msg_type = raw_message.get("type")
        if msg_type != "message":
            return 0

        raw_channel = raw_message.get("channel")
        if isinstance(raw_channel, bytes):
            try:
                channel = raw_channel.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("sse_redis_dropped_undecodable_channel")
                return 0
        elif isinstance(raw_channel, str):
            channel = raw_channel
        else:
            logger.warning("sse_redis_dropped_invalid_channel")
            return 0

        if not channel.startswith(self._channel_prefix):
            logger.warning("sse_redis_dropped_unexpected_channel channel=%s", channel)
            return 0

        channel_tenant_id = channel[len(self._channel_prefix) :]
        try:
            validate_sse_tenant_id(channel_tenant_id)
        except ValueError:
            logger.warning("sse_redis_dropped_invalid_channel_tenant channel=%s", channel)
            return 0

        raw_data = raw_message.get("data")
        if isinstance(raw_data, bytes):
            try:
                data_str = raw_data.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("sse_redis_dropped_undecodable_payload tenant_id=%s", channel_tenant_id)
                return 0
        elif isinstance(raw_data, str):
            data_str = raw_data
        else:
            logger.warning("sse_redis_dropped_non_string_payload tenant_id=%s", channel_tenant_id)
            return 0

        try:
            envelope = json.loads(data_str)
        except json.JSONDecodeError:
            logger.warning("sse_redis_dropped_malformed_json tenant_id=%s", channel_tenant_id)
            return 0

        if not isinstance(envelope, dict):
            logger.warning("sse_redis_dropped_non_object_envelope tenant_id=%s", channel_tenant_id)
            return 0

        envelope_tenant_id = envelope.get("tenant_id")
        if envelope_tenant_id != channel_tenant_id:
            logger.warning(
                "sse_redis_dropped_tenant_mismatch channel_tenant=%s envelope_tenant=%s",
                channel_tenant_id,
                envelope_tenant_id,
            )
            return 0

        event = envelope.get("event")
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("event"), str)
            or not event["event"]
            or not isinstance(event.get("ticket_id"), str)
            or not event["ticket_id"]
        ):
            logger.warning("sse_redis_dropped_invalid_event_schema tenant_id=%s", channel_tenant_id)
            return 0

        return deliver_to_local_queues(self.subscribers_by_tenant, channel_tenant_id, event)

    async def _listen_loop(self) -> None:
        wake_event = self._get_wake_event()
        while not self._closed:
            try:
                await self._apply_pending_ops()
                if not self._subscribed_channels or self._pubsub is None:
                    wake_event.clear()
                    if self._pending_ops or self._closed:
                        continue
                    await wake_event.wait()
                    continue

                if hasattr(self._pubsub, "get_message"):
                    raw_message = await self._pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=self._poll_interval,
                    )
                    if raw_message is not None:
                        self._handle_raw_message(raw_message)
                elif hasattr(self._pubsub, "listen"):
                    async for raw_message in self._pubsub.listen():
                        if self._closed:
                            break
                        self._handle_raw_message(raw_message)
                        await self._apply_pending_ops()
                        if not self._subscribed_channels:
                            break
                else:
                    raise RuntimeError("Redis pubsub object must implement get_message() or listen()")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("sse_redis_listener_error")
                await asyncio.sleep(self._poll_interval)

    async def close(self) -> None:
        self._closed = True
        self._signal_wake()
        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
            self._listener_task = None

        if self._pubsub is not None:
            close_fn = getattr(self._pubsub, "aclose", None) or getattr(self._pubsub, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
            self._pubsub = None

        self._subscribed_channels.clear()
        self._pending_ops.clear()

        if self._owns_client and self._redis is not None:
            close_fn = getattr(self._redis, "aclose", None) or getattr(self._redis, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res


def create_event_bus(
    backend: str | None = None,
    *,
    redis_url: str | None = None,
    redis_client: Any | None = None,
    redis_client_factory: Callable[[str], Any] | None = None,
    subscribers: dict[str, set[asyncio.Queue]] | None = None,
) -> SSEEventBus:
    """Instantiate the configured SSEEventBus from explicit arguments or environment."""
    raw_backend = (
        backend
        if backend is not None
        else os.environ.get(SSE_BUS_BACKEND_ENV, DEFAULT_SSE_BUS_BACKEND)
    )
    normalized = (raw_backend or DEFAULT_SSE_BUS_BACKEND).strip().lower()

    if normalized == "memory":
        return InMemoryEventBus(subscribers=subscribers)

    if normalized == "redis":
        return RedisPubSubEventBus(
            redis_url=redis_url,
            redis_client=redis_client,
            redis_client_factory=redis_client_factory,
            subscribers=subscribers,
        )

    raise ValueError(
        f"Unsupported {SSE_BUS_BACKEND_ENV}={raw_backend!r}; expected 'memory' or 'redis'"
    )
