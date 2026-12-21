"""Reusable structured audit log writer for the control database."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from db.control import get_control_session

_SENSITIVE_DETAIL_KEYS = frozenset(
    {
        "password",
        "new_password",
        "password_hash",
        "token",
        "raw_token",
        "token_hash",
        "session_token",
        "csrf_token",
        "secret",
        "api_key",
        "authorization",
        "cookie",
        "turnstile_token",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            lowered = key_str.lower()
            if lowered in _SENSITIVE_DETAIL_KEYS or any(
                marker in lowered for marker in ("password", "secret", "token", "api_key")
            ):
                continue
            sanitized[key_str] = _sanitize_value(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return value


def record_audit_event(
    action: str,
    actor_type: str,
    actor_id: str | None = None,
    tenant_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: dict[str, Any] | None = None,
    ip_address: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> str:
    """Persist a structured audit log entry to the control database.

    Sensitive keys (passwords, tokens, secrets) are stripped from ``detail`` as
    defense-in-depth before serialization.
    """
    event_id = f"aud_{uuid.uuid4().hex[:16]}"
    safe_detail = _sanitize_value(detail or {})
    detail_json = json.dumps(safe_detail, sort_keys=True, default=str)
    now = _utc_now()

    params = (
        event_id,
        tenant_id,
        actor_type,
        actor_id,
        action,
        target_type,
        target_id,
        detail_json,
        ip_address,
        now,
    )
    sql = """INSERT INTO audit_log
             (id, tenant_id, actor_type, actor_id, action,
              target_type, target_id, detail_json, ip_address, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_control_session() as owned_conn:
            owned_conn.execute(sql, params)

    return event_id
