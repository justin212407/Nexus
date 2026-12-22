import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import traceback
from contextlib import nullcontext
from typing import Set

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from api.stream import broadcast
from config import settings
from db import ops as db_ops
from integrations.providers import (
    TenantProviderError,
    check_tenant_sources_health,
    load_tenant_config,
)
from models.ticket import TicketContext
from pipeline.graph import nexus_graph
from pipeline.state import TenantConfig
from tenants.context import get_current_tenant, tenant_context
from tenants.errors import TenantError
from tenants.secrets import redact_secret_value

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


def check_coral_sources_health(tenant_config: TenantConfig | None = None) -> dict:
    """Check availability of configured signal sources.

    Returns:
        {
            "available_sources": ["intercom", "sentry", "github"],
            "count": int,
            "healthy": bool
        }

    In DEMO_MODE, returns mocked health for all 4 demo fixture sources.
    In live mode, reports only real configured direct-adapter sources
    (intercom, sentry, github) without claiming Slack or Linear.
    """
    # In demo mode, assume all demo fixture sources are available
    if settings.DEMO_MODE:
        return {
            "available_sources": ["sentry", "slack", "github", "linear"],
            "count": 4,
            "healthy": True,
        }

    resolved_config = tenant_config
    if resolved_config is None:
        current_tenant = get_current_tenant()
        if current_tenant is not None and current_tenant.tenant_id:
            try:
                resolved_config = load_tenant_config(current_tenant.tenant_id)
            except (TenantProviderError, TenantError) as exc:
                logger.warning(
                    "Unable to load tenant config during source health check tenant_id=%s: %s",
                    current_tenant.tenant_id,
                    str(exc),
                )
                return {
                    "available_sources": [],
                    "count": 0,
                    "healthy": False,
                }

    health = check_tenant_sources_health(resolved_config)
    logger.info(
        "Live tenant sources health: %s/3 available (%s), %s",
        health["count"],
        ",".join(health["available_sources"]) or "none",
        "healthy" if health["healthy"] else "degraded",
    )
    return health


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
    tenant_config: TenantConfig | None = None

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

                if not settings.DEMO_MODE:
                    resolved_tenant_id = tenant_id
                    if resolved_tenant_id is None:
                        active_tenant = get_current_tenant()
                        resolved_tenant_id = (
                            active_tenant.tenant_id if active_tenant is not None else None
                        )
                    if resolved_tenant_id:
                        tenant_config = load_tenant_config(resolved_tenant_id)

                # CHECK SOURCES HEALTH
                health = check_coral_sources_health(tenant_config=tenant_config)
                await _emit_sse({
                    "event": "sources_checked",
                    "ticket_id": ticket.ticket_id,
                    "available_sources": health["available_sources"],
                    "source_count": health["count"],
                    "healthy": health["healthy"],
                }, tenant_id)

                # Run graph
                invoke_payload: dict = {"ticket": ticket}
                if tenant_config is not None:
                    invoke_payload["tenant_config"] = tenant_config

                final_state = await nexus_graph.ainvoke(invoke_payload)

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
                tenant_secrets = tenant_config.secret_values() if tenant_config else ()
                safe_error = redact_secret_value(str(e), *tenant_secrets)
                safe_tb = redact_secret_value(traceback.format_exc(), *tenant_secrets)
                logger.error(
                    "Pipeline failed for ticket %s (%s): %s\n%s",
                    ticket.ticket_id,
                    type(e).__name__,
                    safe_error,
                    safe_tb,
                )
                await _emit_sse({
                    "event": "error",
                    "ticket_id": ticket.ticket_id,
                    "message": safe_error,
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
