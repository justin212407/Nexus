import asyncio
import datetime
import hashlib
import hmac
import json
import logging
from contextlib import nullcontext
from typing import Set

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from api.stream import broadcast
from config import settings
from db import ops as db_ops
from models.ticket import TicketContext
from pipeline.graph import nexus_graph
from tenants.context import get_current_tenant, tenant_context

logger = logging.getLogger(__name__)
router = APIRouter()

# In-memory dedup store keyed by (tenant_id, ticket_id) when tenant context is bound
# (and accepting bare ticket_id strings for legacy single-tenant tests).
active_ticket_runs: Set[tuple[str, str] | str] = set()

# Optional lock for concurrent access safety
ticket_lock = asyncio.Lock()


def _active_run_key(ticket_id: str, tenant_id: str | None = None) -> tuple[str, str] | str:
    resolved = tenant_id
    if resolved is None:
        ctx = get_current_tenant()
        resolved = ctx.tenant_id if ctx is not None else None
    if resolved:
        return (resolved, ticket_id)
    return ticket_id


def demo_bypass_allowed() -> bool:
    """Allow the local demo bypass only outside production and without a base domain."""
    return bool(
        settings.DEMO_MODE
        and settings.LOCAL_DEV_BYPASS
        and not settings.BASE_DOMAIN
        and not settings.PRODUCTION_MODE
    )


def verify_hmac(body: bytes, signature: str) -> bool:
    if settings.PRODUCTION_MODE and settings.INTERCOM_WEBHOOK_SECRET in (
        "",
        "demo_secret",
    ):
        return False

    expected = hmac.new(
        settings.INTERCOM_WEBHOOK_SECRET.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(
        f"sha256={expected}",
        signature,
    )


def check_coral_sources_health() -> dict:
    """Check availability of Coral sources.
    
    Returns:
        {
            "available_sources": ["sentry", "slack", ...],
            "count": int,
            "healthy": bool  # True if >= 3 sources available
        }
    
    In DEMO_MODE, returns mocked health (all sources available).
    In live mode, test each source with a minimal query.
    """
    # In demo mode, assume all sources are available (don't call real Coral)
    if settings.DEMO_MODE:
        return {
            "available_sources": ["sentry", "slack", "github", "linear"],
            "count": 4,
            "healthy": True,
        }
    
    # In live mode, test each source with a minimal query
    # Only import coral_query if we're actually in live mode
    try:
        from coral.client import coral_query
    except ImportError:
        logger.warning("Could not import coral_query; assuming sources unavailable")
        return {
            "available_sources": [],
            "count": 0,
            "healthy": False,
        }
    
    sources_to_check = {
        "sentry": "SELECT 1 FROM sentry.issues LIMIT 1",
        "slack": "SELECT 1 FROM slack.messages LIMIT 1",
        "github": "SELECT 1 FROM github.deployments LIMIT 1",
        "linear": "SELECT 1 FROM linear.issues LIMIT 1",
    }
    
    available = []
    
    for source_name, query in sources_to_check.items():
        try:
            result = coral_query(query, {})
            # Distinguish timeout (raising error) from empty valid result
            # If we get here with a non-empty list, source is available
            available.append(source_name)
            logger.info(f"Source {source_name} available ✓")
        except Exception as e:
            logger.warning(f"Source {source_name} unavailable: {str(e)}")
    
    count = len(available)
    healthy = count >= 3
    
    logger.info(
        f"Coral sources health: {count}/4 available, "
        f"{'healthy' if healthy else 'degraded'}"
    )
    
    return {
        "available_sources": available,
        "count": count,
        "healthy": healthy,
    }


async def _emit_sse(event: dict, tenant_id: str | None) -> None:
    if tenant_id is not None:
        await broadcast(event, tenant_id=tenant_id)
    else:
        await broadcast(event)


async def run_pipeline(ticket: TicketContext, tenant_id: str | None = None):
    """
    Executes the Nexus graph pipeline for a ticket.
    Sends SSE lifecycle events:
    - started
    - sources_checked
    - completed
    - error
    """
    run_key = _active_run_key(ticket.ticket_id, tenant_id=tenant_id)
    ctx_manager = tenant_context(tenant_id) if tenant_id else nullcontext()

    try:
        with ctx_manager:
            try:
                # START EVENT
                await _emit_sse({
                    "event": "started",
                    "ticket_id": ticket.ticket_id,
                    "customer_email": ticket.customer_email,
                    "message_body": ticket.message_body,
                    "environment": "demo" if settings.DEMO_MODE else "live",
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }, tenant_id)

                # CHECK SOURCES HEALTH
                health = check_coral_sources_health()
                await _emit_sse({
                    "event": "sources_checked",
                    "ticket_id": ticket.ticket_id,
                    "available_sources": health["available_sources"],
                    "source_count": health["count"],
                    "healthy": health["healthy"],
                }, tenant_id)

                # Run graph
                final_state = await nexus_graph.ainvoke({
                    "ticket": ticket
                })

                await _emit_sse({
                    "event": "coral_done",
                    "ticket_id": ticket.ticket_id,
                    "row_count": len(final_state.get("result_set", [])),
                }, tenant_id)

                signals_found = []
                if getattr(final_state.get("sentry_signal"), "found", False):
                    signals_found.append("sentry")
                if getattr(final_state.get("slack_signal"), "found", False):
                    signals_found.append("slack")
                if getattr(final_state.get("deploy_signal"), "found", False):
                    signals_found.append("deploy")
                if getattr(final_state.get("linear_signal"), "found", False):
                    signals_found.append("linear")

                await _emit_sse({
                    "event": "signal_done",
                    "ticket_id": ticket.ticket_id,
                    "signals_found": signals_found,
                }, tenant_id)

                brief = final_state.get("brief")

                await _emit_sse({
                    "event": "synthesis_done",
                    "ticket_id": ticket.ticket_id,
                    "confidence_pct": brief.confidence_pct if brief else 0,
                    "root_cause": brief.root_cause if brief else "unknown",
                }, tenant_id)

                # SUCCESS EVENT
                await _emit_sse({
                    "event": "completed",
                    "ticket_id": ticket.ticket_id,
                    "brief": brief.model_dump() if brief else None,
                }, tenant_id)

            except Exception as e:
                # ERROR EVENT
                logger.error(f"Pipeline failed for ticket {ticket.ticket_id}: {str(e)}", exc_info=True)
                await _emit_sse({
                    "event": "error",
                    "ticket_id": ticket.ticket_id,
                    "message": str(e),
                }, tenant_id)

    finally:
        # Cleanup dedup state
        async with ticket_lock:
            active_ticket_runs.discard(run_key)
            active_ticket_runs.discard(ticket.ticket_id)
        logger.info(f"Pipeline cleanup completed for ticket {ticket.ticket_id}")


@router.post("/webhook/intercom")
async def intercom_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """
    Intercom webhook entrypoint.

    Responsibilities:
    - Verify HMAC signature
    - Parse webhook payload
    - Deduplicate retries
    - Schedule async pipeline execution
    """

    body = await request.body()
    if len(body) > settings.MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Request body too large",
        )

    signature = request.headers.get(
        "X-Hub-Signature-256",
        "",
    )

    if signature == "sha256=demo_bypass":
        if not demo_bypass_allowed():
            raise HTTPException(
                status_code=401,
                detail="Invalid signature",
            )
    elif not verify_hmac(body, signature):
        raise HTTPException(
            status_code=401,
            detail="Invalid signature",
        )

    try:
        payload = json.loads(body)

    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON payload",
        )

    try:
        item = payload["data"]["item"]

        ticket = TicketContext(
            ticket_id=str(item["id"]),

            customer_email=item["user"]["email"],

            message_body=item[
                "conversation_message"
            ]["body"],

            created_at=datetime.datetime.fromisoformat(
                item["created_at"]
            ),

            priority=item.get(
                "priority",
                "normal",
            ),

            tags=[
                tag["name"]
                for tag in (item.get("tags") or {}).get("tags", [])
            ],
        )

    except KeyError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required field: {e}",
        )

    current_tenant = get_current_tenant()
    current_tenant_id = current_tenant.tenant_id if current_tenant is not None else None
    run_key = _active_run_key(ticket.ticket_id, tenant_id=current_tenant_id)

    # DEDUP CHECK
    async with ticket_lock:

        if db_ops.ticket_exists(ticket.ticket_id):
            return {
                "status": "already_processed",
                "ticket_id": ticket.ticket_id,
            }

        # Intercom retry detected
        if run_key in active_ticket_runs or ticket.ticket_id in active_ticket_runs:
            return {
                "status": "duplicate_ignored",
                "ticket_id": ticket.ticket_id,
            }

        # Mark as active
        active_ticket_runs.add(run_key)

    # QUEUE PIPELINE (health check moved inside run_pipeline to keep webhook response fast)
    background_tasks.add_task(
        run_pipeline,
        ticket,
        tenant_id=current_tenant_id,
    )

    # Return response immediately
    return {
        "status": "queued",
        "ticket_id": ticket.ticket_id,
    }
