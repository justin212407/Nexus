"""Feature-flagged outbound Intercom and Slack delivery with receipts and audit logs."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from auth.audit import record_audit_event
from config import settings
from db.control import control_database_path, get_control_session
from tenants.secrets import (
    SecretError,
    get_tenant_provider_settings,
    get_tenant_secret,
    redact_secret_value,
)
from tenants.slugs import validate_tenant_id

logger = logging.getLogger("nexus.outbound")

DEFAULT_OUTBOUND_TIMEOUT_SECONDS = 10.0
MAX_OUTBOUND_RESPONSE_BYTES = 65_536  # 64 KiB
_MAX_ERROR_LENGTH = 500

INTERCOM_REPLY_URL_TEMPLATE = "https://api.intercom.io/conversations/{ticket_id}/reply"
SLACK_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"

# Pluggable httpx transport override for deterministic tests.
_http_transport: httpx.BaseTransport | None = None


@dataclass(frozen=True)
class OutboundDeliveryReceipt:
    """Persisted receipt for a single outbound delivery attempt."""

    id: str
    tenant_id: str
    ticket_id: str
    channel: str
    destination: str
    status: str
    external_id: str | None = None
    http_status: int | None = None
    error_message: str | None = None
    actor_id: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _safe_error(message: str | None, *secrets: str | None) -> str | None:
    if not message:
        return None
    scrubbed = redact_secret_value(str(message).strip(), *secrets)
    if len(scrubbed) > _MAX_ERROR_LENGTH:
        return scrubbed[: _MAX_ERROR_LENGTH - 3] + "..."
    return scrubbed


def _bounded_post_json(
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any],
    secrets: tuple[str | None, ...],
    transport: httpx.BaseTransport | None = None,
    timeout: float = DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_OUTBOUND_RESPONSE_BYTES,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """Execute a bounded, non-redirecting POST with explicit 10s timeout and 64 KiB cap.

    Returns ``(http_status, parsed_json_or_none, redacted_error_or_none)``.
    Never raises for network or HTTP errors.
    """
    effective_transport = transport if transport is not None else _http_transport
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": False,
    }
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    try:
        with httpx.Client(**client_kwargs) as client:
            with client.stream(
                "POST",
                url,
                headers=headers,
                json=json_body,
            ) as response:
                status_code = response.status_code

                raw_content_length = response.headers.get("content-length")
                if raw_content_length is not None:
                    try:
                        if int(raw_content_length) > max_response_bytes:
                            return (
                                status_code,
                                None,
                                f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
                            )
                    except ValueError:
                        pass

                chunks: list[bytes] = []
                total_bytes = 0
                truncated = False
                for chunk in response.iter_bytes():
                    remaining = max_response_bytes - total_bytes
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total_bytes = max_response_bytes
                        truncated = True
                        break
                    chunks.append(chunk)
                    total_bytes += len(chunk)

                if truncated:
                    return (
                        status_code,
                        None,
                        f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
                    )

                raw_bytes = b"".join(chunks)
                parsed: dict[str, Any] | None = None
                if raw_bytes:
                    try:
                        decoded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                        if isinstance(decoded, dict):
                            parsed = decoded
                    except ValueError:
                        parsed = None

                if 300 <= status_code < 400:
                    return (
                        status_code,
                        parsed,
                        f"Unexpected redirect response (HTTP {status_code})",
                    )

                return status_code, parsed, None

    except httpx.HTTPError as exc:
        safe = _safe_error(f"{type(exc).__name__}: {str(exc)}", *secrets)
        return None, None, safe or f"HTTP delivery error ({type(exc).__name__})"
    except Exception as exc:
        safe = _safe_error(f"{type(exc).__name__}: {str(exc)}", *secrets)
        return None, None, safe or f"Outbound delivery error ({type(exc).__name__})"


def _persist_receipt_and_audit(
    *,
    tenant_id: str,
    ticket_id: str,
    channel: str,
    destination: str,
    status: str,
    audit_action: str,
    external_id: str | None = None,
    http_status: int | None = None,
    error_message: str | None = None,
    actor_id: str | None = None,
    ip_address: str | None = None,
    secrets: tuple[str | None, ...] = (),
) -> OutboundDeliveryReceipt:
    """Persist an outbound delivery receipt and matching audit_log row atomically."""
    delivery_id = f"out_{uuid.uuid4().hex[:16]}"
    now = _utc_now()
    safe_error = _safe_error(error_message, *secrets)
    safe_destination = redact_secret_value(destination, *secrets)
    safe_external_id = (
        redact_secret_value(str(external_id), *secrets)
        if external_id is not None
        else None
    )

    actor_type = "user" if actor_id else "system"
    audit_detail: dict[str, Any] = {
        "delivery_id": delivery_id,
        "ticket_id": ticket_id,
        "channel": channel,
        "destination": safe_destination,
        "status": status,
    }
    if safe_external_id is not None:
        audit_detail["external_id"] = safe_external_id
    if http_status is not None:
        audit_detail["http_status"] = http_status
    if safe_error is not None:
        audit_detail["error_message"] = safe_error

    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO outbound_deliveries
               (id, tenant_id, ticket_id, channel, destination, status,
                external_id, http_status, error_message, actor_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                delivery_id,
                tenant_id,
                ticket_id,
                channel,
                safe_destination,
                status,
                safe_external_id,
                http_status,
                safe_error,
                actor_id,
                now,
            ),
        )
        record_audit_event(
            action=audit_action,
            actor_type=actor_type,
            actor_id=actor_id,
            tenant_id=tenant_id,
            target_type="ticket",
            target_id=ticket_id,
            detail=audit_detail,
            ip_address=ip_address,
            conn=conn,
        )

    return OutboundDeliveryReceipt(
        id=delivery_id,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        channel=channel,
        destination=safe_destination,
        status=status,
        external_id=safe_external_id,
        http_status=http_status,
        error_message=safe_error,
        actor_id=actor_id,
        created_at=now,
    )


def _extract_intercom_error(
    status_code: int,
    payload: dict[str, Any] | None,
) -> str:
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and first.get("message"):
                return f"Intercom API error (HTTP {status_code}): {first['message']}"
        if payload.get("message"):
            return f"Intercom API error (HTTP {status_code}): {payload['message']}"
    return f"Intercom API request failed (HTTP {status_code})"


def _extract_intercom_external_id(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    parts = payload.get("conversation_parts")
    if isinstance(parts, dict):
        part_list = parts.get("conversation_parts")
        if isinstance(part_list, list) and part_list:
            last = part_list[-1]
            if isinstance(last, dict) and last.get("id") is not None:
                return str(last["id"])
    if payload.get("id") is not None:
        return str(payload["id"])
    return None


def send_intercom_internal_note(
    tenant_id: str,
    ticket_id: str,
    body: str,
    *,
    actor_id: str | None = None,
    ip_address: str | None = None,
    transport: httpx.BaseTransport | None = None,
    destination: str | None = None,
) -> OutboundDeliveryReceipt:
    """Post an Intercom internal note only when outbound_intercom_enabled is True."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    cleaned_ticket_id = str(ticket_id).strip()
    resolved_destination = (
        destination.strip()
        if isinstance(destination, str) and destination.strip()
        else f"intercom:conversation:{cleaned_ticket_id}"
    )

    provider_settings = get_tenant_provider_settings(validated_tenant_id)
    if provider_settings.get("outbound_intercom_enabled") is not True:
        logger.info(
            "outbound_intercom_blocked_disabled tenant_id=%s ticket_id=%s",
            validated_tenant_id,
            cleaned_ticket_id,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="intercom_note",
            destination=resolved_destination,
            status="disabled",
            audit_action="outbound.intercom_blocked_disabled",
            error_message="Outbound Intercom delivery is disabled for this tenant",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    try:
        token = get_tenant_secret(validated_tenant_id, "intercom")
    except SecretError as exc:
        logger.warning(
            "outbound_intercom_secret_error tenant_id=%s ticket_id=%s error=%s",
            validated_tenant_id,
            cleaned_ticket_id,
            type(exc).__name__,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="intercom_note",
            destination=resolved_destination,
            status="failed",
            audit_action="outbound.intercom_note_failed",
            error_message="Unable to decrypt Intercom API token",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    if not token or not token.strip():
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="intercom_note",
            destination=resolved_destination,
            status="failed",
            audit_action="outbound.intercom_note_failed",
            error_message="Intercom API token is not configured for this tenant",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    cleaned_token = token.strip()
    admin_id = str(provider_settings.get("intercom_admin_id") or "").strip()
    encoded_ticket_id = quote(cleaned_ticket_id, safe="")
    url = INTERCOM_REPLY_URL_TEMPLATE.format(ticket_id=encoded_ticket_id)
    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    request_body: dict[str, Any] = {
        "message_type": "note",
        "type": "admin",
        "admin_id": admin_id,
        "body": body,
    }

    status_code, payload, transport_error = _bounded_post_json(
        url,
        headers=headers,
        json_body=request_body,
        secrets=(cleaned_token,),
        transport=transport,
    )

    if transport_error is not None:
        logger.warning(
            "outbound_intercom_note_failed tenant_id=%s ticket_id=%s status=%s",
            validated_tenant_id,
            cleaned_ticket_id,
            status_code,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="intercom_note",
            destination=resolved_destination,
            status="failed",
            audit_action="outbound.intercom_note_failed",
            http_status=status_code,
            error_message=transport_error,
            actor_id=actor_id,
            ip_address=ip_address,
            secrets=(cleaned_token,),
        )

    if status_code is not None and 200 <= status_code < 300:
        external_id = _extract_intercom_external_id(payload)
        logger.info(
            "outbound_intercom_note_sent tenant_id=%s ticket_id=%s status=%s",
            validated_tenant_id,
            cleaned_ticket_id,
            status_code,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="intercom_note",
            destination=resolved_destination,
            status="sent",
            audit_action="outbound.intercom_note_sent",
            external_id=external_id,
            http_status=status_code,
            actor_id=actor_id,
            ip_address=ip_address,
            secrets=(cleaned_token,),
        )

    raw_error = _extract_intercom_error(status_code or 0, payload)
    logger.warning(
        "outbound_intercom_note_failed tenant_id=%s ticket_id=%s status=%s",
        validated_tenant_id,
        cleaned_ticket_id,
        status_code,
    )
    return _persist_receipt_and_audit(
        tenant_id=validated_tenant_id,
        ticket_id=cleaned_ticket_id,
        channel="intercom_note",
        destination=resolved_destination,
        status="failed",
        audit_action="outbound.intercom_note_failed",
        http_status=status_code,
        error_message=raw_error,
        actor_id=actor_id,
        ip_address=ip_address,
        secrets=(cleaned_token,),
    )


def send_slack_escalation(
    tenant_id: str,
    ticket_id: str,
    message: str,
    *,
    channel: str | None = None,
    actor_id: str | None = None,
    ip_address: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> OutboundDeliveryReceipt:
    """Post a Slack escalation only when outbound_slack_enabled is True."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    cleaned_ticket_id = str(ticket_id).strip()

    provider_settings = get_tenant_provider_settings(validated_tenant_id)
    resolved_channel = (
        (channel or "").strip()
        or str(provider_settings.get("slack_channel") or "").strip()
        or settings.SLACK_ESCALATION_CHANNEL
    )

    if provider_settings.get("outbound_slack_enabled") is not True:
        logger.info(
            "outbound_slack_blocked_disabled tenant_id=%s ticket_id=%s",
            validated_tenant_id,
            cleaned_ticket_id,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="slack_escalation",
            destination=resolved_channel,
            status="disabled",
            audit_action="outbound.slack_blocked_disabled",
            error_message="Outbound Slack delivery is disabled for this tenant",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    try:
        token = get_tenant_secret(validated_tenant_id, "slack")
    except SecretError as exc:
        logger.warning(
            "outbound_slack_secret_error tenant_id=%s ticket_id=%s error=%s",
            validated_tenant_id,
            cleaned_ticket_id,
            type(exc).__name__,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="slack_escalation",
            destination=resolved_channel,
            status="failed",
            audit_action="outbound.slack_escalation_failed",
            error_message="Unable to decrypt Slack bot token",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    if not token or not token.strip():
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="slack_escalation",
            destination=resolved_channel,
            status="failed",
            audit_action="outbound.slack_escalation_failed",
            error_message="Slack bot token is not configured for this tenant",
            actor_id=actor_id,
            ip_address=ip_address,
        )

    cleaned_token = token.strip()
    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    request_body = {
        "channel": resolved_channel,
        "text": message,
    }

    status_code, payload, transport_error = _bounded_post_json(
        SLACK_POST_MESSAGE_URL,
        headers=headers,
        json_body=request_body,
        secrets=(cleaned_token,),
        transport=transport,
    )

    if transport_error is not None:
        logger.warning(
            "outbound_slack_escalation_failed tenant_id=%s ticket_id=%s status=%s",
            validated_tenant_id,
            cleaned_ticket_id,
            status_code,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="slack_escalation",
            destination=resolved_channel,
            status="failed",
            audit_action="outbound.slack_escalation_failed",
            http_status=status_code,
            error_message=transport_error,
            actor_id=actor_id,
            ip_address=ip_address,
            secrets=(cleaned_token,),
        )

    if status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        external_id = (
            str(payload["ts"]) if payload.get("ts") is not None else None
        )
        logger.info(
            "outbound_slack_escalation_sent tenant_id=%s ticket_id=%s",
            validated_tenant_id,
            cleaned_ticket_id,
        )
        return _persist_receipt_and_audit(
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel="slack_escalation",
            destination=resolved_channel,
            status="sent",
            audit_action="outbound.slack_escalation_sent",
            external_id=external_id,
            http_status=200,
            actor_id=actor_id,
            ip_address=ip_address,
            secrets=(cleaned_token,),
        )

    slack_error = (
        str(payload.get("error"))
        if isinstance(payload, dict) and payload.get("error")
        else None
    )
    if status_code == 200 and slack_error:
        raw_error = f"Slack API error: {slack_error}"
    elif status_code == 200:
        raw_error = "Slack API returned ok=false"
    elif slack_error:
        raw_error = f"Slack API error (HTTP {status_code}): {slack_error}"
    else:
        raw_error = f"Slack API request failed (HTTP {status_code})"

    logger.warning(
        "outbound_slack_escalation_failed tenant_id=%s ticket_id=%s status=%s",
        validated_tenant_id,
        cleaned_ticket_id,
        status_code,
    )
    return _persist_receipt_and_audit(
        tenant_id=validated_tenant_id,
        ticket_id=cleaned_ticket_id,
        channel="slack_escalation",
        destination=resolved_channel,
        status="failed",
        audit_action="outbound.slack_escalation_failed",
        http_status=status_code,
        error_message=raw_error,
        actor_id=actor_id,
        ip_address=ip_address,
        secrets=(cleaned_token,),
    )


def list_outbound_deliveries(
    tenant_id: str,
    *,
    ticket_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return recent outbound delivery receipts strictly scoped to tenant_id."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    bounded_limit = max(1, min(int(limit), 200))

    if not control_database_path().exists():
        return []

    params: list[Any] = [validated_tenant_id]
    where_sql = "WHERE tenant_id = ?"
    if ticket_id is not None and str(ticket_id).strip():
        where_sql += " AND ticket_id = ?"
        params.append(str(ticket_id).strip())
    params.append(bounded_limit)

    with get_control_session() as conn:
        rows = conn.execute(
            f"""SELECT id, tenant_id, ticket_id, channel, destination, status,
                       external_id, http_status, error_message, actor_id, created_at
                FROM outbound_deliveries
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?""",
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


__all__ = [
    "DEFAULT_OUTBOUND_TIMEOUT_SECONDS",
    "INTERCOM_REPLY_URL_TEMPLATE",
    "MAX_OUTBOUND_RESPONSE_BYTES",
    "OutboundDeliveryReceipt",
    "SLACK_POST_MESSAGE_URL",
    "list_outbound_deliveries",
    "send_intercom_internal_note",
    "send_slack_escalation",
]
