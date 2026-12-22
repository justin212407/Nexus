"""Explicit, idempotent review actions with feature-flagged live outbound delivery."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api.history import require_dashboard_csrf, require_dashboard_session
from auth.rate_limit import get_client_ip
from auth.sessions import AuthenticatedSession
from config import settings
from db.session import get_session
from integrations.outbound import (
    list_outbound_deliveries,
    send_intercom_internal_note,
    send_slack_escalation,
)
from tenants.context import get_current_tenant
from tenants.errors import TenantError
from tenants.secrets import get_tenant_provider_settings

router = APIRouter(prefix="/tickets", tags=["review"])


class ApprovedAction(BaseModel):
    request_id: str = Field(min_length=8, max_length=100)
    content: str = Field(default="", max_length=20000)
    destination: str = Field(min_length=1, max_length=500)


def _resolve_tenant_id(session: AuthenticatedSession | None) -> str | None:
    if isinstance(session, AuthenticatedSession) and session.tenant_id:
        return session.tenant_id
    current = get_current_tenant()
    if current is not None and current.tenant_id:
        return current.tenant_id
    return None


def _tenant_outbound_settings(tenant_id: str | None) -> dict:
    if not tenant_id:
        return {}
    try:
        return get_tenant_provider_settings(tenant_id)
    except TenantError:
        return {}


@router.get("/config")
def review_config(
    session: AuthenticatedSession | None = Depends(require_dashboard_session),
):
    tenant_id = _resolve_tenant_id(session)
    tenant_settings = _tenant_outbound_settings(tenant_id)
    outbound_intercom_enabled = (
        tenant_settings.get("outbound_intercom_enabled") is True
    )
    outbound_slack_enabled = tenant_settings.get("outbound_slack_enabled") is True
    slack_channel = (
        str(tenant_settings.get("slack_channel") or "").strip()
        or settings.SLACK_ESCALATION_CHANNEL
    )
    return {
        "mode": "demo" if settings.DEMO_MODE else "live",
        "simulated_actions": settings.DEMO_MODE,
        "live_delivery": bool(
            not settings.DEMO_MODE
            and (outbound_intercom_enabled or outbound_slack_enabled)
        ),
        "outbound_intercom_enabled": outbound_intercom_enabled,
        "outbound_slack_enabled": outbound_slack_enabled,
        "slack_channel": slack_channel,
    }


def _find_latest_delivery_for_channel(
    tenant_id: str,
    ticket_id: str,
    channel: str,
) -> dict | None:
    deliveries = list_outbound_deliveries(tenant_id, ticket_id=ticket_id, limit=20)
    for item in deliveries:
        if item.get("channel") == channel:
            return item
    return None


def _execute_live_outbound_action(
    *,
    ticket_id: str,
    action: Literal["note", "escalate"],
    payload: ApprovedAction,
    request: Request,
    session: AuthenticatedSession | None,
):
    tenant_id = _resolve_tenant_id(session)
    if not tenant_id:
        raise HTTPException(404, "Tenant not found.")

    try:
        provider_settings = get_tenant_provider_settings(tenant_id)
    except TenantError as exc:
        raise HTTPException(404, "Tenant not found.") from exc

    if action == "note":
        if provider_settings.get("outbound_intercom_enabled") is not True:
            raise HTTPException(
                409,
                "Outbound Intercom note delivery is disabled for this tenant.",
            )
    else:
        if provider_settings.get("outbound_slack_enabled") is not True:
            raise HTTPException(
                409,
                "Outbound Slack escalation delivery is disabled for this tenant.",
            )

    if not payload.content.strip():
        raise HTTPException(422, "A message is required.")

    with get_session() as db:
        row = db.execute(
            """SELECT i.customer_email, r.ticket_id AS review_ticket_id,
                      r.environment, r.resolved_at
               FROM incidents i LEFT JOIN ticket_reviews r ON i.ticket_id = r.ticket_id
               WHERE i.ticket_id = ?""",
            (ticket_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Ticket not found.")

        if action == "escalate":
            expected_channel = (
                str(provider_settings.get("slack_channel") or "").strip()
                or settings.SLACK_ESCALATION_CHANNEL
            )
            if payload.destination != expected_channel:
                raise HTTPException(
                    409,
                    "The destination changed. Review the action again.",
                )
            destination = expected_channel
            delivery_channel = "slack_escalation"
        else:
            accepted_destinations = {
                f"intercom:conversation:{ticket_id}",
                ticket_id,
                "intercom",
            }
            if row["customer_email"]:
                accepted_destinations.add(row["customer_email"])
            cleaned_dest = payload.destination.strip()
            if cleaned_dest not in accepted_destinations:
                raise HTTPException(
                    409,
                    "The destination changed. Review the action again.",
                )
            destination = cleaned_dest
            delivery_channel = "intercom_note"

        previous = db.execute(
            "SELECT * FROM review_actions WHERE request_id = ?",
            (payload.request_id,),
        ).fetchone()
        if previous:
            if any(
                previous[key] != value
                for key, value in {
                    "ticket_id": ticket_id,
                    "action": action,
                    "content": payload.content,
                    "destination": destination,
                }.items()
            ):
                raise HTTPException(
                    409,
                    "This approval was already used for a different action.",
                )
            latest_delivery = _find_latest_delivery_for_channel(
                tenant_id,
                ticket_id,
                delivery_channel,
            )
            return {
                "status": (
                    latest_delivery["status"] if latest_delivery is not None else "sent"
                ),
                "action": dict(previous),
                "delivery": latest_delivery,
            }

        if row["resolved_at"]:
            raise HTTPException(409, "This ticket is already resolved in NEXUS.")
        has_review_row = row["review_ticket_id"] is not None

    actor_id = session.user_id if isinstance(session, AuthenticatedSession) else None
    client_ip = get_client_ip(request)

    if action == "note":
        receipt = send_intercom_internal_note(
            tenant_id,
            ticket_id,
            payload.content,
            actor_id=actor_id,
            ip_address=client_ip,
            destination=destination,
        )
    else:
        receipt = send_slack_escalation(
            tenant_id,
            ticket_id,
            payload.content,
            channel=destination,
            actor_id=actor_id,
            ip_address=client_ip,
        )

    if receipt.status != "sent":
        return JSONResponse(
            status_code=502,
            content={
                "status": receipt.status,
                "action": None,
                "delivery": receipt.to_dict(),
            },
        )

    recorded = None
    if has_review_row:
        with get_session() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT OR IGNORE INTO review_actions
                   (request_id, ticket_id, action, content, destination)
                   VALUES (?, ?, ?, ?, ?)""",
                (payload.request_id, ticket_id, action, payload.content, destination),
            )
            saved_row = db.execute(
                "SELECT * FROM review_actions WHERE request_id = ?",
                (payload.request_id,),
            ).fetchone()
            recorded = dict(saved_row) if saved_row is not None else None

    return {
        "status": receipt.status,
        "action": recorded,
        "delivery": receipt.to_dict(),
    }


@router.post("/{ticket_id}/{action}")
def review_action(
    ticket_id: str,
    action: Literal["reply", "note", "escalate", "resolve"],
    payload: ApprovedAction,
    request: Request,
    session: AuthenticatedSession | None = Depends(require_dashboard_csrf),
):
    if not settings.DEMO_MODE:
        if action in ("note", "escalate"):
            return _execute_live_outbound_action(
                ticket_id=ticket_id,
                action=action,
                payload=payload,
                request=request,
                session=session,
            )
        raise HTTPException(409, "Live delivery is not available in this iteration.")

    tenant_id = _resolve_tenant_id(session)
    tenant_settings = _tenant_outbound_settings(tenant_id)
    slack_channel = (
        str(tenant_settings.get("slack_channel") or "").strip()
        or settings.SLACK_ESCALATION_CHANNEL
    )

    with get_session() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT i.customer_email, r.environment, r.resolved_at
               FROM incidents i LEFT JOIN ticket_reviews r ON i.ticket_id = r.ticket_id
               WHERE i.ticket_id = ?""",
            (ticket_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Ticket not found.")
        if row["environment"] != "demo":
            raise HTTPException(
                409,
                "Only demo tickets can be used for simulated actions.",
            )
        destination = {
            "reply": row["customer_email"],
            "note": f"intercom:conversation:{ticket_id}",
            "escalate": slack_channel,
            "resolve": "NEXUS workspace",
        }[action]
        if payload.destination != destination:
            raise HTTPException(
                409,
                "The destination changed. Review the action again.",
            )
        if action != "resolve" and not payload.content.strip():
            raise HTTPException(422, "A message is required.")
        if action == "resolve" and payload.content:
            raise HTTPException(422, "Resolution has no message body.")
        previous = db.execute(
            "SELECT * FROM review_actions WHERE request_id = ?",
            (payload.request_id,),
        ).fetchone()
        if previous:
            if any(
                previous[key] != value
                for key, value in {
                    "ticket_id": ticket_id,
                    "action": action,
                    "content": payload.content,
                    "destination": destination,
                }.items()
            ):
                raise HTTPException(
                    409,
                    "This approval was already used for a different action.",
                )
            return {"status": "simulated", "action": dict(previous)}
        if row["resolved_at"]:
            raise HTTPException(409, "This ticket is already resolved in NEXUS.")
        db.execute(
            """INSERT INTO review_actions
               (request_id, ticket_id, action, content, destination)
               VALUES (?, ?, ?, ?, ?)""",
            (payload.request_id, ticket_id, action, payload.content, destination),
        )
        if action == "resolve":
            db.execute(
                """UPDATE ticket_reviews
                   SET resolved_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE ticket_id = ?""",
                (ticket_id,),
            )
        recorded = dict(
            db.execute(
                "SELECT * FROM review_actions WHERE request_id = ?",
                (payload.request_id,),
            ).fetchone()
        )
    return {"status": "simulated", "action": recorded}
