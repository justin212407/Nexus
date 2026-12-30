"""Self-serve company signup, email verification, login, logout, and password reset API."""

from __future__ import annotations

import json
import logging
import re
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auth.audit import record_audit_event
from auth.dependencies import AuthenticatedSession, require_csrf, require_session
from auth.email import (
    EmailDeliveryError,
    build_tenant_base_url,
    send_password_reset_email,
    send_verification_email,
)
from auth.passwords import (
    PasswordValidationError,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from auth.rate_limit import (
    auth_rate_limiter,
    enforce_daily_tenant_signup_cap,
    get_client_ip,
)
from auth.sessions import (
    clear_session_cookie,
    create_session,
    format_utc,
    revoke_all_user_sessions,
    revoke_session,
    set_session_cookie,
    utc_now,
)
from auth.tokens import (
    PURPOSE_EMAIL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    consume_email_token,
    create_email_token,
)
from auth.totp import create_mfa_challenge, is_totp_enabled
from auth.turnstile import TurnstileVerificationError, verify_turnstile
from config import settings
from db.control import get_control_session, init_control_db
from db.migrations import migrate_tenant_db
from tenants.context import get_current_tenant
from tenants.errors import InvalidTenantSlugError
from tenants.service import (
    USABLE_TENANT_STATUSES,
    get_tenant_by_id,
    get_tenant_by_slug,
    tenant_db_path,
)
from tenants.slugs import validate_slug

logger = logging.getLogger("nexus.auth.api")

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_PATTERN = re.compile(
    r"\A[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\Z"
)
_MAX_EMAIL_LENGTH = 254
_MAX_DISPLAY_NAME_LENGTH = 120

_GENERIC_LOGIN_ERROR = "Invalid email or password"
_GENERIC_RESET_RESPONSE = {
    "status": "ok",
    "message": "If an account exists, a reset email has been sent.",
}
_GENERIC_RESEND_RESPONSE = {
    "status": "ok",
    "message": "If an unverified account exists, a verification email has been sent.",
}


class SignupRequest(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=256)
    turnstile_token: str | None = None


class VerifyEmailRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


class ResendVerificationRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    slug: str | None = Field(default=None, max_length=100)
    tenant_slug: str | None = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=256)
    tenant_slug: str | None = Field(default=None, max_length=63)


class PasswordResetRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    tenant_slug: str | None = Field(default=None, max_length=100)
    slug: str | None = Field(default=None, max_length=100)


class PasswordResetConfirmRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)
    new_password: str = Field(..., min_length=1, max_length=256)


def _normalize_email(raw_email: str) -> str:
    return (raw_email or "").strip().lower()


def _validate_email(raw_email: str) -> str:
    normalized = _normalize_email(raw_email)
    if (
        not normalized
        or len(normalized) > _MAX_EMAIL_LENGTH
        or not _EMAIL_PATTERN.fullmatch(normalized)
    ):
        raise HTTPException(status_code=400, detail="Invalid email address")
    return normalized


def _is_single_host_mode() -> bool:
    return bool(settings.SINGLE_HOST_MODE and not settings.BASE_DOMAIN.strip())


def _expected_token_tenant_id() -> str | None:
    """Scope token consumption to the host tenant when resolved in multi-tenant mode."""
    if _is_single_host_mode():
        return None
    multi_tenant = bool(settings.BASE_DOMAIN.strip() or settings.PRODUCTION_MODE)
    if not multi_tenant:
        return None
    current_tenant = get_current_tenant()
    return current_tenant.tenant_id if current_tenant is not None else None


@router.post("/signup", status_code=201)
async def signup(payload: SignupRequest, request: Request):
    """Self-serve company workspace signup with Turnstile, rate limits, and email verification."""
    if not settings.SIGNUP_ENABLED:
        raise HTTPException(status_code=503, detail="Signup is currently disabled")

    client_ip = get_client_ip(request)
    raw_email_key = _normalize_email(payload.email)
    auth_rate_limiter.enforce_ip_and_email(
        "signup",
        client_ip=client_ip,
        email=raw_email_key or None,
    )

    try:
        await verify_turnstile(payload.turnstile_token, remote_ip=client_ip)
    except TurnstileVerificationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    enforce_daily_tenant_signup_cap()

    clean_display_name = payload.display_name.strip()
    if not clean_display_name or len(clean_display_name) > _MAX_DISPLAY_NAME_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Company display_name must be between 1 and {_MAX_DISPLAY_NAME_LENGTH} characters",
        )

    try:
        validated_slug = validate_slug(payload.slug.strip())
    except InvalidTenantSlugError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    normalized_email = _validate_email(payload.email)

    try:
        validate_password_strength(payload.password)
    except PasswordValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    password_digest = hash_password(payload.password)

    init_control_db()
    now_str = format_utc(utc_now())
    tenant_id = f"ten_{uuid.uuid4().hex[:16]}"
    user_id = f"usr_{uuid.uuid4().hex[:16]}"

    with get_control_session(immediate=True) as conn:
        enforce_daily_tenant_signup_cap(conn=conn)

        existing = conn.execute(
            "SELECT id FROM tenants WHERE slug = ?",
            (validated_slug,),
        ).fetchone()
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail="Workspace slug is already taken",
            )

        conn.execute(
            """INSERT INTO tenants
               (id, slug, display_name, status, custom_domain,
                custom_domain_verified, settings_json, created_at, updated_at)
               VALUES (?, ?, ?, 'pending', NULL, 0, ?, ?, ?)""",
            (
                tenant_id,
                validated_slug,
                clean_display_name,
                json.dumps({}, sort_keys=True),
                now_str,
                now_str,
            ),
        )
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role,
                email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', NULL, ?, ?)""",
            (
                user_id,
                tenant_id,
                normalized_email,
                password_digest,
                now_str,
                now_str,
            ),
        )
        created_token = create_email_token(
            tenant_id,
            user_id,
            PURPOSE_EMAIL_VERIFY,
            conn=conn,
        )
        record_audit_event(
            action="auth.signup",
            actor_type="user",
            actor_id=user_id,
            tenant_id=tenant_id,
            target_type="tenant",
            target_id=tenant_id,
            detail={"slug": validated_slug, "role": "owner"},
            ip_address=client_ip,
            conn=conn,
        )

    db_path = tenant_db_path(tenant_id)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    migrate_tenant_db(db_path, tenant_id=tenant_id)

    base_url = build_tenant_base_url(validated_slug, request)
    email_sent = True
    try:
        await send_verification_email(
            to_email=normalized_email,
            tenant_slug=validated_slug,
            display_name=clean_display_name,
            raw_token=created_token.raw_token,
            base_url=base_url,
        )
    except EmailDeliveryError:
        email_sent = False
        logger.error("signup_verification_email_failed tenant_id=%s", tenant_id)

    message = (
        "Workspace created. Please check your email to verify your account."
        if email_sent
        else "Workspace created, but the verification email could not be delivered. Use /auth/verify-email/resend to request a new link."
    )
    return {
        "status": "pending_verification",
        "tenant_id": tenant_id,
        "slug": validated_slug,
        "display_name": clean_display_name,
        "email": normalized_email,
        "email_sent": email_sent,
        "workspace_url": base_url,
        "message": message,
    }


@router.post("/verify-email")
async def verify_email(payload: VerifyEmailRequest, request: Request):
    """Atomically consume a single-use email verification token and activate the workspace."""
    client_ip = get_client_ip(request)
    auth_rate_limiter.enforce_ip_and_email("verify_email", client_ip=client_ip)

    raw_token = payload.token.strip()
    if not raw_token:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired verification token",
        )

    expected_tenant_id = _expected_token_tenant_id()
    now_str = format_utc(utc_now())

    with get_control_session(immediate=True) as conn:
        consumed = consume_email_token(
            raw_token,
            PURPOSE_EMAIL_VERIFY,
            expected_tenant_id=expected_tenant_id,
            conn=conn,
        )
        if consumed is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired verification token",
            )

        tenant_row = conn.execute(
            "SELECT slug, status FROM tenants WHERE id = ?",
            (consumed.tenant_id,),
        ).fetchone()
        if tenant_row is None or tenant_row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if tenant_row["status"] == "suspended":
            raise HTTPException(status_code=403, detail="Tenant suspended")

        # Preserve the provisioning precondition: ensure the tenant SQLite DB
        # exists and is migrated before promoting a pending tenant to active.
        if tenant_row["status"] == "pending":
            db_path = tenant_db_path(consumed.tenant_id)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            migrate_tenant_db(db_path, tenant_id=consumed.tenant_id)

        conn.execute(
            """UPDATE users
               SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ?
               WHERE id = ? AND tenant_id = ?""",
            (now_str, now_str, consumed.user_id, consumed.tenant_id),
        )
        conn.execute(
            """UPDATE tenants
               SET status = 'active', updated_at = ?
               WHERE id = ? AND status = 'pending'""",
            (now_str, consumed.tenant_id),
        )
        conn.execute(
            """UPDATE email_tokens
               SET used_at = ?
               WHERE tenant_id = ? AND user_id = ? AND purpose = ? AND used_at IS NULL""",
            (now_str, consumed.tenant_id, consumed.user_id, PURPOSE_EMAIL_VERIFY),
        )
        record_audit_event(
            action="auth.email_verified",
            actor_type="user",
            actor_id=consumed.user_id,
            tenant_id=consumed.tenant_id,
            target_type="user",
            target_id=consumed.user_id,
            detail={"slug": tenant_row["slug"]},
            ip_address=client_ip,
            conn=conn,
        )
        tenant_slug = tenant_row["slug"]

    return {
        "status": "verified",
        "tenant_id": consumed.tenant_id,
        "slug": tenant_slug,
        "workspace_url": build_tenant_base_url(tenant_slug, request),
        "message": "Email verified. You can now sign in.",
    }


async def _deliver_verification_email_safe(
    *,
    tenant_id: str,
    to_email: str,
    tenant_slug: str,
    display_name: str,
    raw_token: str,
    base_url: str,
) -> None:
    try:
        await send_verification_email(
            to_email=to_email,
            tenant_slug=tenant_slug,
            display_name=display_name,
            raw_token=raw_token,
            base_url=base_url,
        )
    except EmailDeliveryError:
        logger.error("verification_resend_email_failed tenant_id=%s", tenant_id)


async def _deliver_password_reset_email_safe(
    *,
    tenant_id: str,
    to_email: str,
    tenant_slug: str,
    raw_token: str,
    base_url: str,
) -> None:
    try:
        await send_password_reset_email(
            to_email=to_email,
            tenant_slug=tenant_slug,
            raw_token=raw_token,
            base_url=base_url,
        )
    except EmailDeliveryError:
        logger.error("password_reset_email_failed tenant_id=%s", tenant_id)


@router.post("/verify-email/resend")
async def resend_verification(
    payload: ResendVerificationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Resend an email verification link without revealing account existence."""
    client_ip = get_client_ip(request)
    normalized_email = _normalize_email(payload.email)
    auth_rate_limiter.enforce_ip_and_email(
        "verify_resend",
        client_ip=client_ip,
        email=normalized_email or None,
    )

    tenant = None
    requested_slug = (payload.tenant_slug or payload.slug or "").strip().lower() or None
    if _is_single_host_mode():
        if requested_slug:
            tenant = get_tenant_by_slug(requested_slug)
        elif normalized_email:
            with get_control_session() as conn:
                matches = conn.execute(
                    """SELECT t.id AS tenant_id
                       FROM users u
                       JOIN tenants t ON t.id = u.tenant_id
                       WHERE u.email = ?
                         AND u.email_verified_at IS NULL
                         AND t.status IN ('pending', 'active')""",
                    (normalized_email,),
                ).fetchall()
            if len(matches) == 1:
                tenant = get_tenant_by_id(matches[0]["tenant_id"])
    else:
        tenant_ctx = get_current_tenant()
        if tenant_ctx is not None:
            tenant = get_tenant_by_id(tenant_ctx.tenant_id)
        elif requested_slug:
            tenant = get_tenant_by_slug(requested_slug)

    if tenant is not None and tenant.status in USABLE_TENANT_STATUSES:
        created_token = None
        with get_control_session() as conn:
            user_row = conn.execute(
                """SELECT id, email_verified_at
                   FROM users
                   WHERE tenant_id = ? AND email = ?""",
                (tenant.id, normalized_email),
            ).fetchone()

            if user_row is not None and user_row["email_verified_at"] is None:
                created_token = create_email_token(
                    tenant.id,
                    user_row["id"],
                    PURPOSE_EMAIL_VERIFY,
                    conn=conn,
                )
                record_audit_event(
                    action="auth.verification_resent",
                    actor_type="user",
                    actor_id=user_row["id"],
                    tenant_id=tenant.id,
                    target_type="user",
                    target_id=user_row["id"],
                    ip_address=client_ip,
                    conn=conn,
                )

        if created_token is not None:
            base_url = build_tenant_base_url(tenant.slug, request)
            background_tasks.add_task(
                _deliver_verification_email_safe,
                tenant_id=tenant.id,
                to_email=normalized_email,
                tenant_slug=tenant.slug,
                display_name=tenant.display_name,
                raw_token=created_token.raw_token,
                base_url=base_url,
            )

    return _GENERIC_RESEND_RESPONSE


def _complete_login_session(
    *,
    tenant,
    user_row,
    stored_hash: str | None,
    password: str,
    client_ip: str,
    request: Request,
    clear_single_host_lockout: bool = False,
) -> JSONResponse:
    upgraded_hash = (
        hash_password(password) if needs_rehash(stored_hash or "") else None
    )

    auth_rate_limiter.record_login_success(tenant.id, user_row["email"])
    if clear_single_host_lockout:
        auth_rate_limiter.record_login_success("__single_host__", user_row["email"])

    now_str = format_utc(utc_now())
    mfa_challenge = None
    created = None

    with get_control_session(immediate=True) as conn:
        status_row = conn.execute(
            "SELECT status FROM tenants WHERE id = ?",
            (tenant.id,),
        ).fetchone()
        if status_row is None or status_row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if status_row["status"] == "suspended":
            raise HTTPException(status_code=403, detail="Tenant suspended")
        if status_row["status"] != "active":
            raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

        if upgraded_hash is not None:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (upgraded_hash, now_str, user_row["id"]),
            )

        if is_totp_enabled(tenant.id, user_row["id"], conn=conn):
            mfa_challenge = create_mfa_challenge(tenant.id, user_row["id"], conn=conn)
            record_audit_event(
                action="auth.mfa_challenge_issued",
                actor_type="user",
                actor_id=user_row["id"],
                tenant_id=tenant.id,
                target_type="mfa_challenge",
                target_id=mfa_challenge.challenge_id,
                detail={"method": "password"},
                ip_address=client_ip,
                conn=conn,
            )
        else:
            created = create_session(tenant.id, user_row["id"], conn=conn)
            record_audit_event(
                action="auth.login",
                actor_type="user",
                actor_id=user_row["id"],
                tenant_id=tenant.id,
                target_type="session",
                target_id=created.session_id,
                ip_address=client_ip,
                conn=conn,
            )

    if mfa_challenge is not None:
        return JSONResponse(
            status_code=200,
            content={
                "status": "mfa_required",
                "mfa_required": True,
                "mfa_challenge_token": mfa_challenge.raw_token,
                "expires_in_seconds": mfa_challenge.expires_in_seconds,
            },
        )

    assert created is not None
    response = JSONResponse(
        status_code=200,
        content={
            "status": "authenticated",
            "user": {
                "id": user_row["id"],
                "email": user_row["email"],
                "role": user_row["role"],
                "tenant_id": tenant.id,
                "tenant_slug": tenant.slug,
            },
            "csrf_token": created.csrf_token,
        },
    )
    set_session_cookie(response, request, created.raw_token)
    return response


@router.post("/login")
async def login(payload: LoginRequest, request: Request):
    """Authenticate a verified user and issue a host-only session cookie."""
    client_ip = get_client_ip(request)
    normalized_email = _normalize_email(payload.email)
    requested_slug = (payload.tenant_slug or "").strip().lower() or None

    if _is_single_host_mode():
        auth_rate_limiter.enforce_ip_and_email(
            "login",
            client_ip=client_ip,
            email=normalized_email or None,
        )

        if requested_slug is not None:
            tenant = get_tenant_by_slug(requested_slug)
            if tenant is None or tenant.status == "deleted":
                verify_password(None, payload.password)
                auth_rate_limiter.record_login_failure(
                    "__single_host__", normalized_email
                )
                raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)
            if tenant.status == "suspended":
                raise HTTPException(status_code=403, detail="Tenant suspended")

            locked, retry_after = auth_rate_limiter.check_login_lockout(
                tenant.id,
                normalized_email,
            )
            if locked:
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed login attempts. Please try again later.",
                    headers={"Retry-After": str(retry_after)},
                )

            with get_control_session() as conn:
                user_row = conn.execute(
                    """SELECT id, email, password_hash, role, email_verified_at
                       FROM users
                       WHERE tenant_id = ? AND email = ?""",
                    (tenant.id, normalized_email),
                ).fetchone()

            stored_hash = user_row["password_hash"] if user_row is not None else None
            password_ok = verify_password(stored_hash, payload.password)
            if (
                user_row is None
                or not password_ok
                or user_row["email_verified_at"] is None
                or tenant.status != "active"
            ):
                auth_rate_limiter.record_login_failure(tenant.id, normalized_email)
                record_audit_event(
                    action="auth.login_failed",
                    actor_type="anonymous",
                    tenant_id=tenant.id,
                    detail={"reason": "invalid_credentials"},
                    ip_address=client_ip,
                )
                raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

            return _complete_login_session(
                tenant=tenant,
                user_row=user_row,
                stored_hash=stored_hash,
                password=payload.password,
                client_ip=client_ip,
                request=request,
                clear_single_host_lockout=True,
            )

        # Single-host login without explicit tenant_slug: resolve by email + verified password.
        global_locked, global_retry_after = auth_rate_limiter.check_login_lockout(
            "__single_host__",
            normalized_email,
        )
        if global_locked:
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts. Please try again later.",
                headers={"Retry-After": str(global_retry_after)},
            )

        with get_control_session() as conn:
            candidates = conn.execute(
                """SELECT
                       u.id AS id,
                       u.email AS email,
                       u.password_hash AS password_hash,
                       u.role AS role,
                       u.email_verified_at AS email_verified_at,
                       t.id AS tenant_id,
                       t.slug AS tenant_slug,
                       t.status AS tenant_status
                   FROM users u
                   JOIN tenants t ON t.id = u.tenant_id
                   WHERE u.email = ? AND t.status != 'deleted'
                   ORDER BY t.created_at ASC, t.id ASC""",
                (normalized_email,),
            ).fetchall()

        if not candidates:
            verify_password(None, payload.password)
            auth_rate_limiter.record_login_failure("__single_host__", normalized_email)
            record_audit_event(
                action="auth.login_failed",
                actor_type="anonymous",
                detail={"reason": "invalid_credentials"},
                ip_address=client_ip,
            )
            raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

        matched_active = []
        matched_suspended = False
        locked_candidates = []
        failed_candidates = []
        locked_retry_after = 0
        for candidate in candidates:
            is_locked, retry_after = auth_rate_limiter.check_login_lockout(
                candidate["tenant_id"],
                normalized_email,
            )
            if is_locked:
                # Keep constant-time Argon2id work without verifying a locked account.
                verify_password(None, payload.password)
                locked_candidates.append(candidate)
                locked_retry_after = max(locked_retry_after, retry_after)
                continue

            if verify_password(candidate["password_hash"], payload.password):
                if (
                    candidate["email_verified_at"] is not None
                    and candidate["tenant_status"] == "active"
                ):
                    matched_active.append(candidate)
                elif candidate["tenant_status"] == "suspended":
                    matched_suspended = True
                else:
                    failed_candidates.append(candidate)
            else:
                failed_candidates.append(candidate)

        if len(matched_active) == 0:
            if matched_suspended:
                raise HTTPException(status_code=403, detail="Tenant suspended")
            if len(locked_candidates) == len(candidates):
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed login attempts. Please try again later.",
                    headers={"Retry-After": str(locked_retry_after or 60)},
                )
            auth_rate_limiter.record_login_failure("__single_host__", normalized_email)
            for failed in failed_candidates:
                auth_rate_limiter.record_login_failure(
                    failed["tenant_id"],
                    normalized_email,
                )
            record_audit_event(
                action="auth.login_failed",
                actor_type="anonymous",
                tenant_id=(
                    candidates[0]["tenant_id"] if len(candidates) == 1 else None
                ),
                detail={"reason": "invalid_credentials"},
                ip_address=client_ip,
            )
            raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

        if len(matched_active) > 1:
            raise HTTPException(
                status_code=409,
                detail="Multiple workspaces found for this email; please provide your workspace slug",
            )

        selected = matched_active[0]
        tenant = get_tenant_by_id(selected["tenant_id"])
        if tenant is None or tenant.status == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if tenant.status == "suspended":
            raise HTTPException(status_code=403, detail="Tenant suspended")

        return _complete_login_session(
            tenant=tenant,
            user_row=selected,
            stored_hash=selected["password_hash"],
            password=payload.password,
            client_ip=client_ip,
            request=request,
            clear_single_host_lockout=True,
        )

    tenant_ctx = get_current_tenant()
    if tenant_ctx is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    tenant = get_tenant_by_id(tenant_ctx.tenant_id)
    if tenant is None or tenant.status == "deleted":
        raise HTTPException(status_code=404, detail="Tenant not found")
    if tenant.status == "suspended":
        raise HTTPException(status_code=403, detail="Tenant suspended")

    auth_rate_limiter.enforce_ip_and_email(
        "login",
        client_ip=client_ip,
        email=normalized_email or None,
    )

    locked, retry_after = auth_rate_limiter.check_login_lockout(
        tenant.id,
        normalized_email,
    )
    if locked:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    if requested_slug is not None and requested_slug != tenant.slug:
        verify_password(None, payload.password)
        auth_rate_limiter.record_login_failure(tenant.id, normalized_email)
        record_audit_event(
            action="auth.login_failed",
            actor_type="anonymous",
            tenant_id=tenant.id,
            detail={"reason": "invalid_credentials"},
            ip_address=client_ip,
        )
        raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

    with get_control_session() as conn:
        user_row = conn.execute(
            """SELECT id, email, password_hash, role, email_verified_at
               FROM users
               WHERE tenant_id = ? AND email = ?""",
            (tenant.id, normalized_email),
        ).fetchone()

    stored_hash = user_row["password_hash"] if user_row is not None else None
    password_ok = verify_password(stored_hash, payload.password)

    if (
        user_row is None
        or not password_ok
        or user_row["email_verified_at"] is None
        or tenant.status != "active"
    ):
        auth_rate_limiter.record_login_failure(tenant.id, normalized_email)
        record_audit_event(
            action="auth.login_failed",
            actor_type="anonymous",
            tenant_id=tenant.id,
            detail={"reason": "invalid_credentials"},
            ip_address=client_ip,
        )
        raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)

    return _complete_login_session(
        tenant=tenant,
        user_row=user_row,
        stored_hash=stored_hash,
        password=payload.password,
        client_ip=client_ip,
        request=request,
    )


@router.post("/logout")
async def logout(
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Revoke the current session and clear the host-only session cookie."""
    client_ip = get_client_ip(request)
    with get_control_session(immediate=True) as conn:
        revoke_session(session.session_id, tenant_id=session.tenant_id, conn=conn)
        record_audit_event(
            action="auth.logout",
            actor_type="user",
            actor_id=session.user_id,
            tenant_id=session.tenant_id,
            target_type="session",
            target_id=session.session_id,
            ip_address=client_ip,
            conn=conn,
        )

    response = JSONResponse(status_code=200, content={"status": "logged_out"})
    clear_session_cookie(response, request)
    return response


@router.get("/me")
async def me(session: AuthenticatedSession = Depends(require_session)):
    """Return the authenticated user bound to the active host tenant."""
    return {
        "id": session.user_id,
        "email": session.email,
        "role": session.role,
        "tenant_id": session.tenant_id,
        "tenant_slug": session.tenant_slug,
        "csrf_token": session.csrf_token,
    }


@router.post("/password-reset/request")
async def password_reset_request(
    payload: PasswordResetRequest,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Issue a single-use 1h password reset email with a uniform response."""
    client_ip = get_client_ip(request)
    normalized_email = _normalize_email(payload.email)
    auth_rate_limiter.enforce_ip_and_email(
        "password_reset",
        client_ip=client_ip,
        email=normalized_email or None,
    )

    tenant = None
    requested_slug = (payload.tenant_slug or payload.slug or "").strip().lower() or None
    if _is_single_host_mode():
        if requested_slug:
            tenant = get_tenant_by_slug(requested_slug)
        elif normalized_email:
            with get_control_session() as conn:
                matches = conn.execute(
                    """SELECT t.id AS tenant_id
                       FROM users u
                       JOIN tenants t ON t.id = u.tenant_id
                       WHERE u.email = ?
                         AND u.email_verified_at IS NOT NULL
                         AND t.status = 'active'""",
                    (normalized_email,),
                ).fetchall()
            if len(matches) == 1:
                tenant = get_tenant_by_id(matches[0]["tenant_id"])
    else:
        tenant_ctx = get_current_tenant()
        if tenant_ctx is not None:
            tenant = get_tenant_by_id(tenant_ctx.tenant_id)

    if tenant is not None and tenant.status == "active":
        created_token = None
        with get_control_session() as conn:
            user_row = conn.execute(
                """SELECT id
                   FROM users
                   WHERE tenant_id = ? AND email = ? AND email_verified_at IS NOT NULL""",
                (tenant.id, normalized_email),
            ).fetchone()
            if user_row is not None:
                created_token = create_email_token(
                    tenant.id,
                    user_row["id"],
                    PURPOSE_PASSWORD_RESET,
                    conn=conn,
                )
                record_audit_event(
                    action="auth.password_reset_requested",
                    actor_type="user",
                    actor_id=user_row["id"],
                    tenant_id=tenant.id,
                    target_type="user",
                    target_id=user_row["id"],
                    ip_address=client_ip,
                    conn=conn,
                )

        if created_token is not None:
            base_url = build_tenant_base_url(tenant.slug, request)
            background_tasks.add_task(
                _deliver_password_reset_email_safe,
                tenant_id=tenant.id,
                to_email=normalized_email,
                tenant_slug=tenant.slug,
                raw_token=created_token.raw_token,
                base_url=base_url,
            )

    return _GENERIC_RESET_RESPONSE


@router.post("/password-reset/confirm")
async def password_reset_confirm(
    payload: PasswordResetConfirmRequest,
    request: Request,
):
    """Consume a single-use reset token, update the password, and revoke all user sessions."""
    client_ip = get_client_ip(request)
    auth_rate_limiter.enforce_ip_and_email(
        "password_reset_confirm",
        client_ip=client_ip,
    )

    try:
        validate_password_strength(payload.new_password)
    except PasswordValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raw_token = payload.token.strip()
    if not raw_token:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset token",
        )

    new_password_hash = hash_password(payload.new_password)
    expected_tenant_id = _expected_token_tenant_id()
    now_str = format_utc(utc_now())
    user_email: str | None = None

    with get_control_session(immediate=True) as conn:
        consumed = consume_email_token(
            raw_token,
            PURPOSE_PASSWORD_RESET,
            expected_tenant_id=expected_tenant_id,
            conn=conn,
        )
        if consumed is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired reset token",
            )

        tenant_row = conn.execute(
            "SELECT status FROM tenants WHERE id = ?",
            (consumed.tenant_id,),
        ).fetchone()
        if tenant_row is None or tenant_row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if tenant_row["status"] == "suspended":
            raise HTTPException(status_code=403, detail="Tenant suspended")

        user_row = conn.execute(
            "SELECT email FROM users WHERE id = ? AND tenant_id = ?",
            (consumed.user_id, consumed.tenant_id),
        ).fetchone()
        if user_row is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired reset token",
            )
        user_email = user_row["email"]

        conn.execute(
            """UPDATE users
               SET password_hash = ?, updated_at = ?
               WHERE id = ? AND tenant_id = ?""",
            (new_password_hash, now_str, consumed.user_id, consumed.tenant_id),
        )
        conn.execute(
            """UPDATE email_tokens
               SET used_at = ?
               WHERE tenant_id = ? AND user_id = ? AND purpose = ? AND used_at IS NULL""",
            (now_str, consumed.tenant_id, consumed.user_id, PURPOSE_PASSWORD_RESET),
        )
        revoked_count = revoke_all_user_sessions(
            consumed.user_id,
            tenant_id=consumed.tenant_id,
            conn=conn,
        )
        record_audit_event(
            action="auth.password_reset",
            actor_type="user",
            actor_id=consumed.user_id,
            tenant_id=consumed.tenant_id,
            target_type="user",
            target_id=consumed.user_id,
            detail={"revoked_sessions": revoked_count},
            ip_address=client_ip,
            conn=conn,
        )

    if user_email:
        auth_rate_limiter.record_login_success(consumed.tenant_id, user_email)
        auth_rate_limiter.record_login_success("__single_host__", user_email)

    response = JSONResponse(
        status_code=200,
        content={
            "status": "password_reset",
            "message": "Password updated. Please sign in with your new password.",
        },
    )
    clear_session_cookie(response, request)
    return response
