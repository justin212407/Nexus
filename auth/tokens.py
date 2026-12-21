"""Single-use expiring email tokens with atomic consumption."""

from __future__ import annotations

import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import timedelta

from auth.sessions import format_utc, hash_token, parse_utc, utc_now
from db.control import get_control_session

PURPOSE_EMAIL_VERIFY = "email_verify"
PURPOSE_PASSWORD_RESET = "password_reset"  # nosec B105

_DEFAULT_TTL_SECONDS = {
    PURPOSE_EMAIL_VERIFY: 24 * 3600,
    PURPOSE_PASSWORD_RESET: 3600,
}


@dataclass(frozen=True)
class CreatedEmailToken:
    """Newly issued single-use email token containing the raw secret once."""

    token_id: str
    tenant_id: str
    user_id: str
    purpose: str
    raw_token: str
    expires_at: str


@dataclass(frozen=True)
class ConsumedEmailToken:
    """Metadata returned when a single-use email token is atomically consumed."""

    token_id: str
    tenant_id: str
    user_id: str
    purpose: str


def create_email_token(
    tenant_id: str,
    user_id: str,
    purpose: str,
    *,
    ttl_seconds: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> CreatedEmailToken:
    """Create a single-use expiring token, storing only its SHA-256 hash."""
    if purpose not in _DEFAULT_TTL_SECONDS:
        raise ValueError(f"Unsupported email token purpose: {purpose!r}")

    effective_ttl = (
        int(ttl_seconds) if ttl_seconds is not None else _DEFAULT_TTL_SECONDS[purpose]
    )
    if effective_ttl <= 0:
        raise ValueError("Token TTL must be positive")

    raw_token = secrets.token_urlsafe(32)
    token_digest = hash_token(raw_token)
    token_id = f"etk_{uuid.uuid4().hex[:16]}"
    now = utc_now()
    now_str = format_utc(now)
    expires_str = format_utc(now + timedelta(seconds=effective_ttl))

    sql = """INSERT INTO email_tokens
             (id, tenant_id, user_id, purpose, token_hash, expires_at, used_at, created_at)
             VALUES (?, ?, ?, ?, ?, ?, NULL, ?)"""
    params = (
        token_id,
        tenant_id,
        user_id,
        purpose,
        token_digest,
        expires_str,
        now_str,
    )

    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_control_session() as owned_conn:
            owned_conn.execute(sql, params)

    return CreatedEmailToken(
        token_id=token_id,
        tenant_id=tenant_id,
        user_id=user_id,
        purpose=purpose,
        raw_token=raw_token,
        expires_at=expires_str,
    )


def _consume_in_conn(
    conn: sqlite3.Connection,
    raw_token: str,
    purpose: str,
    expected_tenant_id: str | None,
) -> ConsumedEmailToken | None:
    token_digest = hash_token(raw_token)
    now = utc_now()
    now_str = format_utc(now)

    row = conn.execute(
        """SELECT id, tenant_id, user_id, purpose, expires_at, used_at
           FROM email_tokens
           WHERE token_hash = ? AND purpose = ?""",
        (token_digest, purpose),
    ).fetchone()
    if row is None:
        return None

    if expected_tenant_id is not None and row["tenant_id"] != expected_tenant_id:
        return None
    if row["used_at"] is not None:
        return None
    if parse_utc(row["expires_at"]) <= now:
        return None

    cursor = conn.execute(
        """UPDATE email_tokens
           SET used_at = ?
           WHERE id = ? AND used_at IS NULL AND expires_at > ?""",
        (now_str, row["id"], now_str),
    )
    if cursor.rowcount != 1:
        return None

    return ConsumedEmailToken(
        token_id=row["id"],
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        purpose=row["purpose"],
    )


def consume_email_token(
    raw_token: str,
    purpose: str,
    *,
    expected_tenant_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> ConsumedEmailToken | None:
    """Atomically consume a single-use token inside a BEGIN IMMEDIATE transaction.

    Returns ``None`` if the token does not exist, has the wrong purpose or
    tenant, is expired, or has already been consumed.
    """
    if not raw_token or purpose not in _DEFAULT_TTL_SECONDS:
        return None

    if conn is not None:
        return _consume_in_conn(conn, raw_token, purpose, expected_tenant_id)

    with get_control_session(immediate=True) as tx_conn:
        return _consume_in_conn(tx_conn, raw_token, purpose, expected_tenant_id)
