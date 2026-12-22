"""Broadcast live SSE events strictly scoped to each tenant workspace."""

from __future__ import annotations

import asyncio
import json
import logging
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
) -> AsyncGenerator[str, None]:
    """Yield SSE frames exclusively for a single tenant's event queue."""
    resolved_tenant_id = _resolve_tenant_id(tenant_id)
    if not resolved_tenant_id:
        raise ValueError("Tenant context is required for SSE stream")

    queue: asyncio.Queue = asyncio.Queue(maxsize=128)
    bucket = subscribers_by_tenant.setdefault(resolved_tenant_id, set())
    bucket.add(queue)
    try:
        yield ": connected\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
                yield f"data: {json.dumps(event)}\n\n"
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        tenant_bucket = subscribers_by_tenant.get(resolved_tenant_id)
        if tenant_bucket is not None:
            tenant_bucket.discard(queue)
            if not tenant_bucket:
                subscribers_by_tenant.pop(resolved_tenant_id, None)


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

    if active_sse_connection_count(resolved_tenant_id) >= max_connections:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Maximum concurrent SSE connections exceeded "
                f"({max_connections}) for this tenant"
            ),
            headers={"Retry-After": "30"},
        )

    return StreamingResponse(
        event_generator(tenant_id=resolved_tenant_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
