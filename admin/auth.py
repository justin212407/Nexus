"""Platform admin accounts, opaque sessions, host-only cookies, and dependencies."""

from __future__ import annotations

import re
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Depends, HTTPException, Request, Response

from auth.audit import record_audit_event
from auth.csrf import validate_csrf_token, verify_same_origin
from auth.passwords import hash_password, needs_rehash, verify_password
from auth.rate_limit import auth_rate_limiter
from auth.sessions import (
    format_utc,
    hash_token,
    parse_utc,
    should_use_secure_cookie,
    utc_now,
)
from config import settings
from db.control import (
    DATABASE_INTEGRITY_ERRORS,
    control_db_exists,
    get_control_session,
    init_control_db,
    is_postgres_control_db,
)
from security.hosts import normalize_host

_EMAIL_PATTERN = re.compile(
    r"\A[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\Z"
)
_VALID_ADMIN_STATUSES = frozenset({"active", "suspended", "disabled"})
_ADMIN_LOCKOUT_SCOPE = "__platform_admin__"
_GENERIC_ADMIN_LOGIN_ERROR = "Invalid email or password"


@dataclass(frozen=True)
class PlatformAdminRecord:
    """Control-database platform administrator record."""

    id: str
    email: str
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AuthenticatedAdminSession:
    """Validated platform admin session."""

    session_id: str
    admin_id: str
    email: str
    csrf_token: str


@dataclass(frozen=True)
class CreatedAdminSession:
    """Newly minted platform admin session carrying the one-time raw token."""

    session_id: str
    admin_id: str
    raw_token: str
    csrf_token: str
    expires_at: str


def _normalize_email(raw_email: str) -> str:
    return (raw_email or "").strip().lower()


def _row_to_admin(row: sqlite3.Row) -> PlatformAdminRecord:
    return PlatformAdminRecord(
        id=row["id"],
        email=row["email"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def admin_hostname() -> str:
    """Return the configured platform admin host when BASE_DOMAIN is set."""
    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    if not base_domain:
        return ""
    subdomain = (settings.ADMIN_SUBDOMAIN or "admin").strip().lower().rstrip(".") or "admin"
    return f"{subdomain}.{base_domain}"


def enforce_admin_host(request: Request) -> None:
    """Restrict /admin/* endpoints to admin.{BASE_DOMAIN} in multi-tenant/production mode."""
    if not (settings.BASE_DOMAIN.strip() or settings.PRODUCTION_MODE):
        return
    if settings.SINGLE_HOST_MODE and not settings.BASE_DOMAIN.strip():
        return

    expected = admin_hostname()
    actual = normalize_host(request.headers.get("host"))
    if not expected or actual != expected:
        raise HTTPException(status_code=404, detail="Not Found")


def create_platform_admin(
    email: str,
    password: str,
    *,
    status: str = "active",
) -> PlatformAdminRecord:
    """Create a platform administrator with an Argon2id password hash."""
    normalized_email = _normalize_email(email)
    if (
        not normalized_email
        or len(normalized_email) > 254
        or not _EMAIL_PATTERN.fullmatch(normalized_email)
    ):
        raise ValueError("Invalid admin email address")

    if status not in _VALID_ADMIN_STATUSES:
        raise ValueError(f"Invalid platform admin status: {status!r}")

    password_digest = hash_password(password)
    if is_postgres_control_db() or not control_db_exists():
        init_control_db()

    admin_id = f"adm_{uuid.uuid4().hex[:16]}"
    now_str = format_utc(utc_now())

    with get_control_session(immediate=True) as conn:
        try:
            conn.execute(
                """INSERT INTO platform_admins
                   (id, email, password_hash, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (admin_id, normalized_email, password_digest, status, now_str, now_str),
            )
        except DATABASE_INTEGRITY_ERRORS as exc:
            raise ValueError("Platform admin with this email already exists") from exc

        row = conn.execute(
            "SELECT id, email, status, created_at, updated_at FROM platform_admins WHERE id = ?",
            (admin_id,),
        ).fetchone()

    return _row_to_admin(row)


def create_admin_session(
    admin_id: str,
    *,
    ttl_hours: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> CreatedAdminSession:
    """Mint an opaque platform admin session token and store only its SHA-256 hash."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_token(raw_token)
    csrf_token = secrets.token_urlsafe(32)
    session_id = f"ases_{uuid.uuid4().hex[:16]}"

    effective_ttl = max(
        1,
        int(ttl_hours if ttl_hours is not None else settings.SESSION_TTL_HOURS),
    )
    now = utc_now()
    now_str = format_utc(now)
    expires_str = format_utc(now + timedelta(hours=effective_ttl))

    sql = """INSERT INTO admin_sessions
             (id, admin_id, token_hash, csrf_token,
              expires_at, revoked_at, created_at, last_seen_at)
             VALUES (?, ?, ?, ?, ?, NULL, ?, ?)"""
    params = (
        session_id,
        admin_id,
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

    return CreatedAdminSession(
        session_id=session_id,
        admin_id=admin_id,
        raw_token=raw_token,
        csrf_token=csrf_token,
        expires_at=expires_str,
    )


def validate_admin_session_token(
    raw_token: str | None,
) -> AuthenticatedAdminSession | None:
    """Validate an opaque platform admin session token against admin_sessions."""
    if not raw_token or not control_db_exists():
        return None

    token_digest = hash_token(raw_token)
    now = utc_now()

    with get_control_session() as conn:
        row = conn.execute(
            """SELECT
                   s.id AS session_id,
                   s.admin_id AS admin_id,
                   s.csrf_token AS csrf_token,
                   s.expires_at AS expires_at,
                   s.revoked_at AS revoked_at,
                   a.email AS email,
                   a.status AS admin_status
               FROM admin_sessions s
               JOIN platform_admins a ON a.id = s.admin_id
               WHERE s.token_hash = ?""",
            (token_digest,),
        ).fetchone()

        if row is None:
            return None
        if row["revoked_at"] is not None:
            return None
        if parse_utc(row["expires_at"]) <= now:
            return None
        if row["admin_status"] != "active":
            return None

        conn.execute(
            "UPDATE admin_sessions SET last_seen_at = ? WHERE id = ?",
            (format_utc(now), row["session_id"]),
        )

    return AuthenticatedAdminSession(
        session_id=row["session_id"],
        admin_id=row["admin_id"],
        email=row["email"],
        csrf_token=row["csrf_token"],
    )


def revoke_admin_session(
    session_id: str,
    *,
    admin_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Revoke a single active platform admin session."""
    now_str = format_utc(utc_now())
    if admin_id is not None:
        sql = """UPDATE admin_sessions
                 SET revoked_at = ?
                 WHERE id = ? AND admin_id = ? AND revoked_at IS NULL"""
        params: tuple = (now_str, session_id, admin_id)
    else:
        sql = """UPDATE admin_sessions
                 SET revoked_at = ?
                 WHERE id = ? AND revoked_at IS NULL"""
        params = (now_str, session_id)

    if conn is not None:
        cursor = conn.execute(sql, params)
        return cursor.rowcount > 0

    with get_control_session() as owned_conn:
        cursor = owned_conn.execute(sql, params)
        return cursor.rowcount > 0


def revoke_all_admin_sessions(
    admin_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Revoke all active sessions belonging to a platform admin."""
    now_str = format_utc(utc_now())
    sql = """UPDATE admin_sessions
             SET revoked_at = ?
             WHERE admin_id = ? AND revoked_at IS NULL"""
    params = (now_str, admin_id)

    if conn is not None:
        cursor = conn.execute(sql, params)
        return int(cursor.rowcount)

    with get_control_session() as owned_conn:
        cursor = owned_conn.execute(sql, params)
        return int(cursor.rowcount)


def authenticate_platform_admin(
    email: str,
    password: str,
    *,
    client_ip: str | None = None,
) -> tuple[PlatformAdminRecord, CreatedAdminSession]:
    """Authenticate a platform administrator and mint a new admin session."""
    normalized_email = _normalize_email(email)
    auth_rate_limiter.enforce_ip_and_email(
        "admin_login",
        client_ip=client_ip or "unknown",
        email=normalized_email or None,
    )

    locked, retry_after = auth_rate_limiter.check_login_lockout(
        _ADMIN_LOCKOUT_SCOPE,
        normalized_email,
    )
    if locked:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    admin_row = None
    if control_db_exists():
        with get_control_session() as conn:
            admin_row = conn.execute(
                """SELECT id, email, password_hash, status, created_at, updated_at
                   FROM platform_admins
                   WHERE email = ?""",
                (normalized_email,),
            ).fetchone()

    stored_hash = admin_row["password_hash"] if admin_row is not None else None
    password_ok = verify_password(stored_hash, password)

    if admin_row is None or not password_ok or admin_row["status"] != "active":
        auth_rate_limiter.record_login_failure(_ADMIN_LOCKOUT_SCOPE, normalized_email)
        if control_db_exists():
            record_audit_event(
                action="admin.login_failed",
                actor_type="anonymous",
                detail={"reason": "invalid_credentials"},
                ip_address=client_ip,
            )
        raise HTTPException(status_code=401, detail=_GENERIC_ADMIN_LOGIN_ERROR)

    upgraded_hash = (
        hash_password(password) if needs_rehash(stored_hash or "") else None
    )

    auth_rate_limiter.record_login_success(_ADMIN_LOCKOUT_SCOPE, normalized_email)
    now_str = format_utc(utc_now())

    with get_control_session(immediate=True) as conn:
        refreshed = conn.execute(
            """SELECT id, email, status, created_at, updated_at
               FROM platform_admins
               WHERE id = ?""",
            (admin_row["id"],),
        ).fetchone()
        if refreshed is None or refreshed["status"] != "active":
            raise HTTPException(status_code=401, detail=_GENERIC_ADMIN_LOGIN_ERROR)

        if upgraded_hash is not None:
            conn.execute(
                "UPDATE platform_admins SET password_hash = ?, updated_at = ? WHERE id = ?",
                (upgraded_hash, now_str, admin_row["id"]),
            )

        created = create_admin_session(admin_row["id"], conn=conn)
        record_audit_event(
            action="admin.login",
            actor_type="platform_admin",
            actor_id=admin_row["id"],
            target_type="admin_session",
            target_id=created.session_id,
            ip_address=client_ip,
            conn=conn,
        )

    return _row_to_admin(refreshed), created


def set_admin_session_cookie(
    response: Response,
    request: Request,
    raw_token: str,
    *,
    max_age_seconds: int | None = None,
) -> None:
    """Set the strictly host-only platform admin session cookie (never Domain=)."""
    max_age = (
        int(max_age_seconds)
        if max_age_seconds is not None
        else max(1, int(settings.SESSION_TTL_HOURS)) * 3600
    )
    secure = should_use_secure_cookie(
        request
    ) or settings.ADMIN_SESSION_COOKIE_NAME.startswith("__Secure-")
    response.set_cookie(
        key=settings.ADMIN_SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_admin_session_cookie(response: Response, request: Request) -> None:
    """Clear the strictly host-only platform admin session cookie."""
    secure = should_use_secure_cookie(
        request
    ) or settings.ADMIN_SESSION_COOKIE_NAME.startswith("__Secure-")
    response.delete_cookie(
        key=settings.ADMIN_SESSION_COOKIE_NAME,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def require_platform_admin(request: Request) -> AuthenticatedAdminSession:
    """Require a valid platform admin session on the admin host.

    Regular tenant session cookies are ignored and never accepted here.
    """
    enforce_admin_host(request)

    raw_token = request.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Admin authentication required")

    session = validate_admin_session_token(raw_token)
    if session is None:
        raise HTTPException(status_code=401, detail="Admin authentication required")

    return session


def require_platform_admin_csrf(
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin),
) -> AuthenticatedAdminSession:
    """Verify same-origin and CSRF token for state-changing platform admin routes."""
    verify_same_origin(request)
    validate_csrf_token(request, session.csrf_token)
    return session
