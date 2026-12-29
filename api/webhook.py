import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import traceback
from contextlib import nullcontext
from typing import Set

from fastapi import APIRouter, HTTPException, Request

from api.stream import broadcast
from config import settings
from db import ops as db_ops
from integrations.providers import (
    TenantProviderError,
    check_tenant_sources_health,
    load_tenant_config,
)
from jobs.queue import enqueue_job, get_job_by_ticket, ticket_to_job_payload
from jobs.worker import job_worker
from models.ticket import TicketContext
from pipeline.graph import nexus_graph
from pipeline.state import TenantConfig
from tenants.context import TenantContext, get_current_tenant, tenant_context
from tenants.errors import (
    InvalidTenantSlugError,
    TenantError,
    TenantNotFoundError,
    TenantStatusError,
)
from tenants.quotas import (
    TenantQuotaExceededError,
    check_and_record_webhook_quota,
    rollback_quota_events,
)
from tenants.secrets import SecretError, get_tenant_secret, redact_secret_value
from tenants.service import (
    USABLE_TENANT_STATUSES,
    get_tenant_by_slug,
    tenant_db_path,
)
from tenants.slugs import validate_slug

logger = logging.getLogger(__name__)
router = APIRouter()

# Backwards-compatible in-memory set retained for legacy direct run_pipeline tests.
# Durable webhook deduplication is enforced in SQLite via jobs UNIQUE(tenant_id, ticket_id).
active_ticket_runs: Set[tuple[str, str] | str] = set()
ticket_lock = asyncio.Lock()


class PipelineExecutionError(RuntimeError):
    """Redacted pipeline execution error raised to the durable job worker."""

    def __init__(self, message: str, *, sse_emitted: bool = True) -> None:
        super().__init__(message)
        self.sse_emitted = sse_emitted


def _active_run_key(ticket_id: str, tenant_id: str | None = None) -> tuple[str, str] | str:
    resolved = tenant_id
    if resolved is None:
        ctx = get_current_tenant()
        resolved = ctx.tenant_id if ctx is not None else None
    if resolved:
        return (resolved, ticket_id)
    return ticket_id


def _is_multitenant_mode() -> bool:
    return bool(
        settings.PRODUCTION_MODE
        or settings.BASE_DOMAIN.strip()
        or settings.SINGLE_HOST_MODE
    )


def demo_bypass_allowed() -> bool:
    """Allow the local demo bypass only outside production and without a base domain."""
    return bool(
        settings.DEMO_MODE
        and settings.LOCAL_DEV_BYPASS
        and not settings.BASE_DOMAIN.strip()
        and not settings.PRODUCTION_MODE
        and not settings.SINGLE_HOST_MODE
    )


def _resolve_webhook_secret(tenant_id: str | None) -> str | None:
    """Resolve the HMAC secret for the active tenant.

    In multi-tenant or production mode, always requires that tenant's encrypted
    ``intercom_webhook`` secret and fails closed when missing or unreadable.
    In local single-tenant mode, falls back to ``settings.INTERCOM_WEBHOOK_SECRET``
    when the default tenant has no stored ``intercom_webhook`` secret.
    """
    if tenant_id:
        try:
            tenant_secret = get_tenant_secret(tenant_id, "intercom_webhook")
        except SecretError as exc:
            logger.warning(
                "Unable to decrypt intercom_webhook secret tenant_id=%s error=%s",
                tenant_id,
                type(exc).__name__,
            )
            return None

        if tenant_secret and tenant_secret.strip():
            cleaned = tenant_secret.strip()
            if settings.PRODUCTION_MODE and cleaned == "demo_secret":
                return None
            return cleaned

    if _is_multitenant_mode():
        return None

    fallback = (settings.INTERCOM_WEBHOOK_SECRET or "").strip()
    if not fallback:
        return None
    if settings.PRODUCTION_MODE and fallback == "demo_secret":
        return None
    return fallback


def verify_hmac(body: bytes, signature: str, *, secret: str | None = None) -> bool:
    resolved_secret = settings.INTERCOM_WEBHOOK_SECRET if secret is None else secret
    if not resolved_secret:
        return False
    if settings.PRODUCTION_MODE and resolved_secret in ("", "demo_secret"):
        return False

    expected = hmac.new(
        resolved_secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(
        f"sha256={expected}",
        signature,
    )


def verify_tenant_webhook_signature(
    body: bytes,
    signature: str,
    *,
    tenant_id: str | None,
) -> bool:
    """Verify an Intercom webhook signature against the resolved tenant secret."""
    resolved_secret = _resolve_webhook_secret(tenant_id)
    if not resolved_secret:
        return False
    return verify_hmac(body, signature, secret=resolved_secret)


def check_coral_sources_health(tenant_config: TenantConfig | None = None) -> dict:
    """Check availability of configured signal sources without blocking probes.

    Returns:
        {
            "available_sources": ["intercom", "sentry", "github"],
            "count": int,
            "healthy": bool
        }

    In DEMO_MODE, returns mocked health for all 4 demo fixture sources.
    In live mode, reports only real configured direct-adapter sources
    (intercom, sentry, github) from the already-loaded tenant configuration
    without running per-ticket subprocess or network health probes.
    """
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


async def run_pipeline(
    ticket: TicketContext,
    tenant_id: str | None = None,
    *,
    raise_on_error: bool = False,
):
    """Execute the Nexus graph pipeline for a ticket inside tenant context.

    Emits tenant-scoped SSE lifecycle events:
    - started
    - sources_checked
    - coral_done
    - signal_done
    - synthesis_done
    - completed (or error)
    """
    run_key = _active_run_key(ticket.ticket_id, tenant_id=tenant_id)
    ctx_manager = tenant_context(tenant_id) if tenant_id else nullcontext()
    tenant_config: TenantConfig | None = None

    try:
        with ctx_manager:
            try:
                # START EVENT
                await _emit_sse(
                    {
                        "event": "started",
                        "ticket_id": ticket.ticket_id,
                        "customer_email": ticket.customer_email,
                        "message_body": ticket.message_body,
                        "environment": "demo" if settings.DEMO_MODE else "live",
                        "timestamp": datetime.datetime.now(
                            datetime.timezone.utc
                        ).isoformat(),
                    },
                    tenant_id,
                )

                if not settings.DEMO_MODE:
                    resolved_tenant_id = tenant_id
                    if resolved_tenant_id is None:
                        active_tenant = get_current_tenant()
                        resolved_tenant_id = (
                            active_tenant.tenant_id
                            if active_tenant is not None
                            else None
                        )
                    if resolved_tenant_id:
                        tenant_config = load_tenant_config(resolved_tenant_id)

                # CHECK SOURCES HEALTH (fast config inspection, no hot-path probes)
                health = check_coral_sources_health(tenant_config=tenant_config)
                await _emit_sse(
                    {
                        "event": "sources_checked",
                        "ticket_id": ticket.ticket_id,
                        "available_sources": health["available_sources"],
                        "source_count": health["count"],
                        "healthy": health["healthy"],
                    },
                    tenant_id,
                )

                # Run graph
                invoke_payload: dict = {"ticket": ticket}
                if tenant_config is not None:
                    invoke_payload["tenant_config"] = tenant_config

                final_state = await nexus_graph.ainvoke(invoke_payload)

                await _emit_sse(
                    {
                        "event": "coral_done",
                        "ticket_id": ticket.ticket_id,
                        "row_count": len(final_state.get("result_set", [])),
                    },
                    tenant_id,
                )

                signals_found = []
                if getattr(final_state.get("sentry_signal"), "found", False):
                    signals_found.append("sentry")
                if getattr(final_state.get("slack_signal"), "found", False):
                    signals_found.append("slack")
                if getattr(final_state.get("deploy_signal"), "found", False):
                    signals_found.append("deploy")
                if getattr(final_state.get("linear_signal"), "found", False):
                    signals_found.append("linear")

                await _emit_sse(
                    {
                        "event": "signal_done",
                        "ticket_id": ticket.ticket_id,
                        "signals_found": signals_found,
                    },
                    tenant_id,
                )

                brief = final_state.get("brief")
                persisted_brief: dict | None = None
                try:
                    persisted_brief = db_ops.get_brief_by_ticket_id(ticket.ticket_id)
                except Exception:
                    persisted_brief = None

                completed_brief = (
                    persisted_brief
                    if persisted_brief is not None
                    else (brief.model_dump() if brief else None)
                )

                await _emit_sse(
                    {
                        "event": "synthesis_done",
                        "ticket_id": ticket.ticket_id,
                        "confidence_pct": (
                            completed_brief.get("confidence_pct", 0)
                            if isinstance(completed_brief, dict)
                            else 0
                        ),
                        "root_cause": (
                            completed_brief.get("root_cause", "unknown")
                            if isinstance(completed_brief, dict)
                            else "unknown"
                        ),
                    },
                    tenant_id,
                )

                # SUCCESS EVENT
                await _emit_sse(
                    {
                        "event": "completed",
                        "ticket_id": ticket.ticket_id,
                        "brief": completed_brief,
                    },
                    tenant_id,
                )
                return final_state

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
                await _emit_sse(
                    {
                        "event": "error",
                        "ticket_id": ticket.ticket_id,
                        "message": safe_error,
                    },
                    tenant_id,
                )
                if raise_on_error:
                    raise PipelineExecutionError(
                        safe_error,
                        sse_emitted=True,
                    ) from e

    finally:
        async with ticket_lock:
            active_ticket_runs.discard(run_key)
            active_ticket_runs.discard(ticket.ticket_id)
        logger.info("Pipeline cleanup completed for ticket %s", ticket.ticket_id)


async def _process_intercom_webhook(
    request: Request,
    active_tenant: TenantContext,
    *,
    body: bytes | None = None,
) -> dict:
    """Shared Intercom webhook ingress pipeline for a validated tenant context."""
    raw_body = await request.body() if body is None else body
    if len(raw_body) > settings.MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Request body too large",
        )

    if (
        active_tenant is None
        or not active_tenant.tenant_id
        or active_tenant.status not in USABLE_TENANT_STATUSES
    ):
        raise HTTPException(
            status_code=404,
            detail="Tenant not found",
        )

    signature = request.headers.get("X-Hub-Signature-256", "")

    if signature == "sha256=demo_bypass":
        if not demo_bypass_allowed():
            raise HTTPException(
                status_code=401,
                detail="Invalid signature",
            )
    elif not verify_tenant_webhook_signature(
        raw_body,
        signature,
        tenant_id=active_tenant.tenant_id,
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid signature",
        )

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON payload",
        )

    try:
        item = payload["data"]["item"]
        raw_ticket_id = item["id"]
        if raw_ticket_id is None:
            raise HTTPException(
                status_code=400,
                detail="Missing required field: id",
            )
        cleaned_ticket_id = str(raw_ticket_id).strip()
        if not cleaned_ticket_id:
            raise HTTPException(
                status_code=400,
                detail="Missing required field: id",
            )

        ticket = TicketContext(
            ticket_id=cleaned_ticket_id,
            customer_email=item["user"]["email"],
            message_body=item["conversation_message"]["body"],
            created_at=datetime.datetime.fromisoformat(item["created_at"]),
            priority=item.get("priority", "normal"),
            tags=[
                tag["name"]
                for tag in (item.get("tags") or {}).get("tags", [])
            ],
        )
    except HTTPException:
        raise
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required field: {e}",
        )

    with tenant_context(active_tenant):
        if db_ops.ticket_exists(ticket.ticket_id):
            return {
                "status": "already_processed",
                "ticket_id": ticket.ticket_id,
            }

        existing_job = get_job_by_ticket(active_tenant.tenant_id, ticket.ticket_id)
        if existing_job is not None:
            return {
                "status": "duplicate_ignored",
                "ticket_id": ticket.ticket_id,
                "job_id": existing_job.id,
            }

        try:
            quota_result = check_and_record_webhook_quota(
                active_tenant.tenant_id,
                ticket.ticket_id,
            )
        except TenantQuotaExceededError as exc:
            raise HTTPException(
                status_code=429,
                detail=exc.detail,
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from exc
        except (TenantNotFoundError, TenantStatusError):
            raise HTTPException(
                status_code=404,
                detail="Tenant not found",
            )

        try:
            job, created = enqueue_job(
                active_tenant.tenant_id,
                ticket.ticket_id,
                ticket_to_job_payload(ticket),
            )
        except (TenantNotFoundError, TenantStatusError):
            rollback_quota_events(quota_result.event_ids)
            raise HTTPException(
                status_code=404,
                detail="Tenant not found",
            )
        except Exception:
            rollback_quota_events(quota_result.event_ids)
            raise

    if not created:
        rollback_quota_events(quota_result.event_ids)
        return {
            "status": "duplicate_ignored",
            "ticket_id": ticket.ticket_id,
            "job_id": job.id,
        }

    worker = getattr(request.app.state, "job_worker", None) or job_worker
    worker.notify()

    return {
        "status": "queued",
        "ticket_id": ticket.ticket_id,
        "job_id": job.id,
    }


@router.post("/webhook/intercom")
async def intercom_webhook(request: Request):
    """Per-tenant Intercom webhook ingress backed by the durable SQLite jobs queue.

    Responsibilities:
    - Enforce body size limit and active tenant host context
    - Verify per-tenant Intercom HMAC-SHA256 signature before parsing or enqueueing
    - Parse and validate TicketContext payload
    - Deduplicate already-processed tickets and in-flight/queued retries
    - Enqueue a durable job and wake the in-process worker immediately
    """
    body = await request.body()
    if len(body) > settings.MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Request body too large",
        )

    current_tenant = get_current_tenant()
    if (
        current_tenant is None
        or not current_tenant.tenant_id
        or current_tenant.status not in USABLE_TENANT_STATUSES
    ):
        raise HTTPException(
            status_code=404,
            detail="Tenant not found",
        )

    return await _process_intercom_webhook(request, current_tenant, body=body)


@router.post("/webhook/intercom/{tenant_slug}")
async def intercom_webhook_for_tenant(tenant_slug: str, request: Request):
    """Path-scoped Intercom webhook ingress for single-host deployments."""
    body = await request.body()
    if len(body) > settings.MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Request body too large",
        )

    try:
        validated_slug = validate_slug(tenant_slug.strip())
    except InvalidTenantSlugError:
        raise HTTPException(status_code=404, detail="Tenant not found")

    # Only permit independent path-based tenant selection when SINGLE_HOST_MODE
    # is explicitly enabled with an empty BASE_DOMAIN. Otherwise require an
    # already host-bound tenant matching tenant_slug.
    single_host = bool(settings.SINGLE_HOST_MODE and not settings.BASE_DOMAIN.strip())
    if not single_host:
        host_tenant = get_current_tenant()
        if (
            host_tenant is None
            or not host_tenant.tenant_id
            or host_tenant.slug != validated_slug
        ):
            raise HTTPException(status_code=404, detail="Tenant not found")

    tenant = get_tenant_by_slug(validated_slug)
    if tenant is None or tenant.status == "deleted":
        raise HTTPException(status_code=404, detail="Tenant not found")
    if tenant.status == "suspended":
        raise HTTPException(status_code=403, detail="Tenant suspended")
    if tenant.status != "active":
        raise HTTPException(status_code=404, detail="Tenant not found")

    resolved_ctx = TenantContext(
        tenant_id=tenant.id,
        slug=tenant.slug,
        status=tenant.status,
        db_path=tenant_db_path(tenant.id),
    )
    return await _process_intercom_webhook(request, resolved_ctx, body=body)
