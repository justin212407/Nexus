"""Dispatch analysis results, honoring per-tenant outbound feature flags."""

from __future__ import annotations

import logging

from config import settings
from integrations.intercom import format_intercom_note
from integrations.outbound import (
    send_intercom_internal_note,
    send_slack_escalation,
)
from pipeline.state import NexusState
from tenants.context import get_current_tenant
from tenants.errors import TenantError
from tenants.secrets import get_tenant_provider_settings

logger = logging.getLogger(__name__)


def _format_live_slack_message(brief, ticket) -> str:
    severity = getattr(brief, "severity", "unknown")
    confidence = int(getattr(brief, "confidence_pct", 0))
    root_cause = str(getattr(brief, "root_cause", "unknown")).replace("_", " ").title()
    summary = getattr(brief, "engineer_summary", "") or getattr(brief, "summary", "")
    return (
        f"NEXUS Escalation - Ticket {ticket.ticket_id}\n"
        f"Severity: {severity} | Confidence: {confidence}% | Root Cause: {root_cause}\n"
        f"{summary}"
    ).strip()


def _resolve_tenant_id(state: NexusState) -> str | None:
    tenant_config = state.get("tenant_config")
    if tenant_config is not None and getattr(tenant_config, "tenant_id", None):
        return str(tenant_config.tenant_id)
    current = get_current_tenant()
    if current is not None and current.tenant_id:
        return current.tenant_id
    return None


def run_dispatch_agent(state: NexusState) -> dict:
    """Hold briefs for review unless live mode AND explicit tenant outbound flags are enabled."""
    ticket = state["ticket"]
    brief = state.get("brief")

    if settings.DEMO_MODE or brief is None:
        logger.info(
            "[%s] Analysis ready for review; no outbound dispatch",
            ticket.ticket_id,
        )
        return {"dispatched": False}

    tenant_id = _resolve_tenant_id(state)
    if not tenant_id:
        logger.info(
            "[%s] No active tenant context; skipping outbound dispatch",
            ticket.ticket_id,
        )
        return {"dispatched": False}

    try:
        provider_settings = get_tenant_provider_settings(tenant_id)
    except TenantError:
        logger.warning(
            "[%s] Unable to load tenant settings for outbound dispatch tenant_id=%s",
            ticket.ticket_id,
            tenant_id,
        )
        return {"dispatched": False}

    intercom_enabled = provider_settings.get("outbound_intercom_enabled") is True
    slack_enabled = provider_settings.get("outbound_slack_enabled") is True

    if not intercom_enabled and not slack_enabled:
        logger.info(
            "[%s] Outbound feature flags disabled for tenant_id=%s; no outbound dispatch",
            ticket.ticket_id,
            tenant_id,
        )
        return {"dispatched": False}

    dispatched = False
    if intercom_enabled:
        note_body = format_intercom_note(brief)
        receipt = send_intercom_internal_note(
            tenant_id,
            ticket.ticket_id,
            note_body,
        )
        if receipt.status == "sent":
            dispatched = True

    if slack_enabled:
        slack_message = _format_live_slack_message(brief, ticket)
        receipt = send_slack_escalation(
            tenant_id,
            ticket.ticket_id,
            slack_message,
        )
        if receipt.status == "sent":
            dispatched = True

    return {"dispatched": dispatched}
