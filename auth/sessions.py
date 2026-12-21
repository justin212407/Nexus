"""Opaque session token storage, validation, revocation, and host-only cookies."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Request, Response

from config import settings
from db.control import control_database_path, get_control_session
from tenants.service import USABLE_TENANT_STATUSES


@dataclass(frozen=True)
class AuthenticatedSession:
    """Validated user session bound to a single tenant."""

    session_id: str
    user_id: str
    tenant_id: str
    email: str
    role: str
    csrf_token: str
    tenant_slug: str = ""


@dataclass(frozen=True)
class CreatedSession:
    """Newly minted session containing the one-time raw cookie value."""

    session_id: str
    tenant_id: str
    user_id: str
    raw_token: str
    csrf_token: str
    expires_at: str


def utc_now() -> datetime:
    """Return the current aware UTC timestamp."""
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    """Format an aware UTC datetime in canonical sortable ISO-8601 form."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp stored in SQLite."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def hash_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of an opaque bearer/session/email token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_session(
    tenant_id: str,
    user_id: str,
    *,
    ttl_hours: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> CreatedSession:
    """Mint a new opaque session token and store only its SHA-256 hash."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_token(raw_token)
    csrf_token = secrets.token_urlsafe(32)
    session_id = f"ses_{uuid.uuid4().hex[:16]}"

    effective_ttl = max(1, int(ttl_hours if ttl_hours is not None else settings.SESSION_TTL_HOURS))
    now = utc_now()
    now_str = format_utc(now)
    expires_str = format_utc(now + timedelta(hours=effective_ttl))

    sql = """INSERT INTO sessions
             (id, tenant_id, user_id, token_hash, csrf_token,
              expires_at, revoked_at, created_at, last_seen_at)
             VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)"""
    params = (
        session_id,
        tenant_id,
        user_id,
        token_hash,
        csrf_token,
        expires_str,
        now_str,
        now_str,
    )

    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_control_session() as owned_conn:
            owned_conn.execute(sql, params)

    return CreatedSession(
        session_id=session_id,
        tenant_id=tenant_id,
        user_id=user_id,
        raw_token=raw_token,
        csrf_token=csrf_token,
        expires_at=expires_str,
    )


def validate_session_token(
    raw_token: str | None,
    *,
    expected_tenant_id: str,
) -> AuthenticatedSession | None:
    """Validate an opaque session token against the control DB and host tenant."""
    if not raw_token or not expected_tenant_id:
        return None
    if not control_database_path().exists():
        return None

    token_digest = hash_token(raw_token)
    now = utc_now()

    with get_control_session() as conn:
        row = conn.execute(
            """SELECT
                   s.id AS session_id,
                   s.tenant_id AS session_tenant_id,
                   s.user_id AS user_id,
                   s.csrf_token AS csrf_token,
                   s.expires_at AS expires_at,
                   s.revoked_at AS revoked_at,
                   u.email AS email,
                   u.role AS role,
                   u.email_verified_at AS email_verified_at,
                   t.slug AS tenant_slug,
                   t.status AS tenant_status
               FROM sessions s
               JOIN users u ON u.id = s.user_id AND u.tenant_id = s.tenant_id
               JOIN tenants t ON t.id = s.tenant_id
               WHERE s.token_hash = ?""",
            (token_digest,),
        ).fetchone()

        if row is None:
            return None
        if row["revoked_at"] is not None:
            return None
        if parse_utc(row["expires_at"]) <= now:
            return None
        if not hmac.compare_digest(row["session_tenant_id"], expected_tenant_id):
            return None
        if row["tenant_status"] not in USABLE_TENANT_STATUSES:
            return None
        if row["email_verified_at"] is None:
            return None

        conn.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (format_utc(now), row["session_id"]),
        )

    return AuthenticatedSession(
        session_id=row["session_id"],
        user_id=row["user_id"],
        tenant_id=row["session_tenant_id"],
        email=row["email"],
        role=row["role"],
        csrf_token=row["csrf_token"],
        tenant_slug=row["tenant_slug"],
    )


def revoke_session(
    session_id: str,
    *,
    tenant_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Revoke a single active session."""
    now_str = format_utc(utc_now())
    if tenant_id is not None:
        sql = """UPDATE sessions
                 SET revoked_at = ?
                 WHERE id = ? AND tenant_id = ? AND revoked_at IS NULL"""
        params: tuple = (now_str, session_id, tenant_id)
    else:
        sql = """UPDATE sessions
                 SET revoked_at = ?
                 WHERE id = ? AND revoked_at IS NULL"""
        params = (now_str, session_id)

    if conn is not None:
        cursor = conn.execute(sql, params)
        return cursor.rowcount > 0

    with get_control_session() as owned_conn:
        cursor = owned_conn.execute(sql, params)
        return cursor.rowcount > 0


def revoke_all_user_sessions(
    user_id: str,
    *,
    tenant_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Revoke all active sessions belonging to a user."""
    now_str = format_utc(utc_now())
    if tenant_id is not None:
        sql = """UPDATE sessions
                 SET revoked_at = ?
                 WHERE user_id = ? AND tenant_id = ? AND revoked_at IS NULL"""
        params: tuple = (now_str, user_id, tenant_id)
    else:
        sql = """UPDATE sessions
                 SET revoked_at = ?
                 WHERE user_id = ? AND revoked_at IS NULL"""
        params = (now_str, user_id)

    if conn is not None:
        cursor = conn.execute(sql, params)
        return int(cursor.rowcount)

    with get_control_session() as owned_conn:
        cursor = owned_conn.execute(sql, params)
        return int(cursor.rowcount)


def should_use_secure_cookie(request: Request) -> bool:
    """Return True when the session cookie must carry the Secure attribute."""
    if settings.PRODUCTION_MODE:
        return True
    if request.url.scheme.lower() == "https":
        return True
    if settings.TRUST_PROXY_HEADERS:
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "")
            .split(",", 1)[0]
            .strip()
            .lower()
        )
        if forwarded_proto == "https":
            return True
    return False


def set_session_cookie(
    response: Response,
    request: Request,
    raw_token: str,
    *,
    max_age_seconds: int | None = None,
) -> None:
    """Set the strictly host-only session cookie (never setting Domain=)."""
    max_age = (
        int(max_age_seconds)
        if max_age_seconds is not None
        else max(1, int(settings.SESSION_TTL_HOURS)) * 3600
    )
    secure = should_use_secure_cookie(request) or settings.SESSION_COOKIE_NAME.startswith(
        "__Secure-"
    )
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    """Clear the strictly host-only session cookie (never setting Domain=)."""
    secure = should_use_secure_cookie(request) or settings.SESSION_COOKIE_NAME.startswith(
        "__Secure-"
    )
    response.delete_cookie(
        key=settings.SESSION_COOKIE_NAME,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
