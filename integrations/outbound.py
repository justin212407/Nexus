"""Feature-flagged outbound Intercom and Slack delivery with receipts and audit logs."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import uuid
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from auth.audit import record_audit_event
from config import settings
from db.control import (
    DATABASE_INTEGRITY_ERRORS,
    control_db_exists,
    get_control_session,
)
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
_MAX_COMPRESSED_WIRE_BYTES = MAX_OUTBOUND_RESPONSE_BYTES * 4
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
    request_id: str | None = None
    payload_hash: str | None = None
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


def _row_to_receipt(row: sqlite3.Row) -> OutboundDeliveryReceipt:
    keys = row.keys()
    return OutboundDeliveryReceipt(
        id=row["id"],
        tenant_id=row["tenant_id"],
        ticket_id=row["ticket_id"],
        channel=row["channel"],
        destination=row["destination"],
        status=row["status"],
        request_id=row["request_id"] if "request_id" in keys else None,
        payload_hash=row["payload_hash"] if "payload_hash" in keys else None,
        external_id=row["external_id"],
        http_status=row["http_status"],
        error_message=row["error_message"],
        actor_id=row["actor_id"],
        created_at=row["created_at"],
    )


def compute_delivery_payload_hash(
    ticket_id: str,
    action: str,
    destination: str,
    content: str,
) -> str:
    """Compute a deterministic SHA-256 digest binding an approval to its exact payload."""
    canonical = json.dumps(
        {
            "ticket_id": str(ticket_id),
            "action": str(action),
            "destination": str(destination),
            "content": str(content),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def get_outbound_delivery_by_request(
    tenant_id: str,
    request_id: str,
) -> OutboundDeliveryReceipt | None:
    """Fetch an exact outbound delivery row by (tenant_id, request_id)."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    cleaned_req_id = str(request_id or "").strip()
    if not cleaned_req_id or not control_db_exists():
        return None
    with get_control_session() as conn:
        row = conn.execute(
            """SELECT id, tenant_id, ticket_id, channel, destination, status,
                      request_id, payload_hash, external_id, http_status,
                      error_message, actor_id, created_at
               FROM outbound_deliveries
               WHERE tenant_id = ? AND request_id = ?""",
            (validated_tenant_id, cleaned_req_id),
        ).fetchone()
    return _row_to_receipt(row) if row is not None else None


def reserve_outbound_delivery(
    tenant_id: str,
    ticket_id: str,
    channel: str,
    destination: str,
    *,
    request_id: str,
    payload_hash: str,
    actor_id: str | None = None,
) -> tuple[OutboundDeliveryReceipt, bool]:
    """Atomically reserve an outbound delivery row as 'pending' before making an HTTP call.

    Returns ``(receipt, True)`` when a new reservation is created, or
    ``(existing_receipt, False)`` when ``(tenant_id, request_id)`` already exists.
    """
    validated_tenant_id = validate_tenant_id(tenant_id)
    cleaned_ticket_id = str(ticket_id).strip()
    cleaned_request_id = str(request_id).strip()
    delivery_id = f"out_{uuid.uuid4().hex[:16]}"
    now = _utc_now()

    with get_control_session(immediate=True) as conn:
        conn.execute("SAVEPOINT reserve_outbound")
        try:
            conn.execute(
                """INSERT INTO outbound_deliveries
                   (id, tenant_id, ticket_id, channel, destination, status,
                    request_id, payload_hash, external_id, http_status,
                    error_message, actor_id, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL, NULL, NULL, ?, ?)""",
                (
                    delivery_id,
                    validated_tenant_id,
                    cleaned_ticket_id,
                    channel,
                    destination,
                    cleaned_request_id,
                    payload_hash,
                    actor_id,
                    now,
                ),
            )
            conn.execute("RELEASE SAVEPOINT reserve_outbound")
        except DATABASE_INTEGRITY_ERRORS:
            conn.execute("ROLLBACK TO SAVEPOINT reserve_outbound")
            conn.execute("RELEASE SAVEPOINT reserve_outbound")
            existing = conn.execute(
                """SELECT id, tenant_id, ticket_id, channel, destination, status,
                          request_id, payload_hash, external_id, http_status,
                          error_message, actor_id, created_at
                   FROM outbound_deliveries
                   WHERE tenant_id = ? AND request_id = ?""",
                (validated_tenant_id, cleaned_request_id),
            ).fetchone()
            if existing is None:
                raise
            return _row_to_receipt(existing), False

    return (
        OutboundDeliveryReceipt(
            id=delivery_id,
            tenant_id=validated_tenant_id,
            ticket_id=cleaned_ticket_id,
            channel=channel,
            destination=destination,
            status="pending",
            request_id=cleaned_request_id,
            payload_hash=payload_hash,
            actor_id=actor_id,
            created_at=now,
        ),
        True,
    )


def finalize_outbound_delivery(
    delivery_id: str,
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
    """Finalize a pre-reserved 'pending' outbound delivery row and write audit_log atomically."""
    validated_tenant_id = validate_tenant_id(tenant_id)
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
            """UPDATE outbound_deliveries
               SET status = ?,
                   external_id = ?,
                   http_status = ?,
                   error_message = ?
               WHERE id = ? AND tenant_id = ?""",
            (
                status,
                safe_external_id,
                http_status,
                safe_error,
                delivery_id,
                validated_tenant_id,
            ),
        )
        row = conn.execute(
            """SELECT id, tenant_id, ticket_id, channel, destination, status,
                      request_id, payload_hash, external_id, http_status,
                      error_message, actor_id, created_at
               FROM outbound_deliveries
               WHERE id = ? AND tenant_id = ?""",
            (delivery_id, validated_tenant_id),
        ).fetchone()
        record_audit_event(
            action=audit_action,
            actor_type=actor_type,
            actor_id=actor_id,
            tenant_id=validated_tenant_id,
            target_type="ticket",
            target_id=ticket_id,
            detail=audit_detail,
            ip_address=ip_address,
            conn=conn,
        )

    assert row is not None
    return _row_to_receipt(row)


def _read_bounded_body(
    response: httpx.Response,
    *,
    deadline: float,
    max_response_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Read response bytes from iter_raw() with wall-clock deadline and decompression cap."""
    raw_encoding = (response.headers.get("content-encoding") or "").strip().lower()
    if raw_encoding in ("", "identity"):
        mode = "identity"
    elif raw_encoding == "gzip":
        mode = "gzip"
    elif raw_encoding == "deflate":
        mode = "deflate"
    else:
        return None, f"Unsupported Content-Encoding: {raw_encoding}"

    if mode == "identity":
        raw_content_length = response.headers.get("content-length")
        if raw_content_length is not None:
            try:
                if int(raw_content_length) > max_response_bytes:
                    return (
                        None,
                        f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
                    )
            except ValueError:
                pass

    decompressor: Any | None = None
    if mode == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif mode == "deflate":
        decompressor = zlib.decompressobj(zlib.MAX_WBITS)

    chunks: list[bytes] = []
    total_output_bytes = 0
    total_wire_bytes = 0
    max_wire_bytes = max(max_response_bytes * 4, _MAX_COMPRESSED_WIRE_BYTES)

    # Real network and streaming responses are unconsumed -> read via iter_raw().
    # Pre-materialized in-memory MockTransport responses expose raw bytes via _content.
    if response.is_stream_consumed and hasattr(response, "_content"):
        raw_iterable = (response._content,)
    else:
        raw_iterable = response.iter_raw()

    for raw_chunk in raw_iterable:
        if time.monotonic() > deadline:
            return None, "Outbound request exceeded total timeout deadline"

        if not raw_chunk:
            continue

        total_wire_bytes += len(raw_chunk)
        if total_wire_bytes > max_wire_bytes:
            return (
                None,
                f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
            )

        remaining = max_response_bytes - total_output_bytes
        if mode == "identity":
            if len(raw_chunk) > remaining:
                return (
                    None,
                    f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
                )
            chunks.append(raw_chunk)
            total_output_bytes += len(raw_chunk)
        else:
            assert decompressor is not None
            try:
                decompressed = decompressor.decompress(raw_chunk, remaining + 1)
            except zlib.error:
                if mode == "deflate" and total_output_bytes == 0:
                    try:
                        decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                        decompressed = decompressor.decompress(raw_chunk, remaining + 1)
                    except zlib.error:
                        return None, "Failed to decompress response body"
                else:
                    return None, "Failed to decompress response body"

            if len(decompressed) > remaining or decompressor.unconsumed_tail:
                return (
                    None,
                    f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
                )
            if decompressed:
                chunks.append(decompressed)
                total_output_bytes += len(decompressed)

        if time.monotonic() > deadline:
            return None, "Outbound request exceeded total timeout deadline"

    if decompressor is not None:
        remaining = max_response_bytes - total_output_bytes
        try:
            tail = decompressor.flush(remaining + 1)
        except zlib.error:
            return None, "Failed to decompress response body"
        if len(tail) > remaining:
            return (
                None,
                f"Response exceeded maximum size limit ({max_response_bytes} bytes)",
            )
        if tail:
            chunks.append(tail)
            total_output_bytes += len(tail)

    return b"".join(chunks), None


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
    """Execute a bounded, non-redirecting POST with wall-clock deadline and 64 KiB cap.

    Returns ``(http_status, parsed_json_or_none, redacted_error_or_none)``.
    Never raises for network, timeout, decompression, or HTTP errors.
    """
    effective_transport = transport if transport is not None else _http_transport
    effective_timeout = max(0.05, float(timeout))
    deadline = time.monotonic() + effective_timeout

    effective_headers = {**headers, "Accept-Encoding": "identity"}
    client_kwargs: dict[str, Any] = {
        "timeout": effective_timeout,
        "follow_redirects": False,
    }
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    try:
        with httpx.Client(**client_kwargs) as client:
            with client.stream(
                "POST",
                url,
                headers=effective_headers,
                json=json_body,
            ) as response:
                status_code = response.status_code

                if 300 <= status_code < 400:
                    return (
                        status_code,
                        None,
                        f"Unexpected redirect response (HTTP {status_code})",
                    )

                raw_bytes, read_error = _read_bounded_body(
                    response,
                    deadline=deadline,
                    max_response_bytes=max_response_bytes,
                )
                if read_error is not None:
                    return status_code, None, _safe_error(read_error, *secrets)

                parsed: dict[str, Any] | None = None
                if raw_bytes:
                    try:
                        decoded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                        if isinstance(decoded, dict):
                            parsed = decoded
                    except ValueError:
                        parsed = None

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
    delivery_id: str | None = None,
    request_id: str | None = None,
    payload_hash: str | None = None,
    external_id: str | None = None,
    http_status: int | None = None,
    error_message: str | None = None,
    actor_id: str | None = None,
    ip_address: str | None = None,
    secrets: tuple[str | None, ...] = (),
) -> OutboundDeliveryReceipt:
    """Persist or finalize an outbound delivery receipt and matching audit_log row atomically."""
    if delivery_id is not None:
        return finalize_outbound_delivery(
            delivery_id,
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            channel=channel,
            destination=destination,
            status=status,
            audit_action=audit_action,
            external_id=external_id,
            http_status=http_status,
            error_message=error_message,
            actor_id=actor_id,
            ip_address=ip_address,
            secrets=secrets,
        )

    new_delivery_id = f"out_{uuid.uuid4().hex[:16]}"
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
        "delivery_id": new_delivery_id,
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
                request_id, payload_hash, external_id, http_status,
                error_message, actor_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_delivery_id,
                tenant_id,
                ticket_id,
                channel,
                safe_destination,
                status,
                request_id,
                payload_hash,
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
        id=new_delivery_id,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        channel=channel,
        destination=safe_destination,
        status=status,
        request_id=request_id,
        payload_hash=payload_hash,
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
    delivery_id: str | None = None,
    request_id: str | None = None,
    payload_hash: str | None = None,
    timeout: float = DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
        timeout=timeout,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
        delivery_id=delivery_id,
        request_id=request_id,
        payload_hash=payload_hash,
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
    delivery_id: str | None = None,
    request_id: str | None = None,
    payload_hash: str | None = None,
    timeout: float = DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
        timeout=timeout,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
            delivery_id=delivery_id,
            request_id=request_id,
            payload_hash=payload_hash,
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
        delivery_id=delivery_id,
        request_id=request_id,
        payload_hash=payload_hash,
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

    if not control_db_exists():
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
                       request_id, payload_hash, external_id, http_status,
                       error_message, actor_id, created_at
                FROM outbound_deliveries
                {where_sql}
                ORDER BY created_at DESC, id DESC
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
    "compute_delivery_payload_hash",
    "finalize_outbound_delivery",
    "get_outbound_delivery_by_request",
    "list_outbound_deliveries",
    "reserve_outbound_delivery",
    "send_intercom_internal_note",
    "send_slack_escalation",
]
