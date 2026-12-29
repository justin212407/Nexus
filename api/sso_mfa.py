"""TOTP two-factor authentication and Google/Microsoft OIDC SSO API routes."""

from __future__ import annotations

import hmac
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from auth.audit import record_audit_event
from auth.dependencies import AuthenticatedSession, require_csrf, require_session
from auth.email import (
    build_tenant_base_url,
    extract_forwarded_host,
    extract_forwarded_proto,
    validate_public_base_url,
)
from auth.oidc import (
    OIDC_FLOW_COOKIE_NAME,
    OidcError,
    clear_oidc_flow_cookie,
    create_flow_state,
    exchange_code_for_tokens,
    get_provider_config,
    list_configured_providers,
    set_oidc_flow_cookie,
    verify_flow_cookie,
    verify_id_token,
)
from auth.passwords import verify_password
from auth.rate_limit import auth_rate_limiter, get_client_ip
from auth.sessions import (
    create_session,
    format_utc,
    hash_token,
    set_session_cookie,
    utc_now,
)
from auth.totp import (
    TotpAlreadyEnabledError,
    TotpInvalidCodeError,
    TotpNotEnabledError,
    TotpNotEnrolledError,
    confirm_totp_enrollment,
    consume_mfa_challenge,
    create_mfa_challenge,
    disable_totp,
    enroll_totp,
    get_totp_status,
    is_totp_enabled,
)
from config import settings
from db.control import control_db_exists, get_control_session
from security.hosts import is_host_allowed, normalize_host
from tenants.context import get_current_tenant
from tenants.secrets import SecretDecryptionError, SecretMasterKeyError
from tenants.service import TenantRecord, get_tenant_by_id, get_tenant_by_slug

logger = logging.getLogger("nexus.auth.sso_mfa")

router = APIRouter(prefix="/auth", tags=["auth-sso-mfa"])


class TotpConfirmRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=16)


class TotpDisableRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)
    code: str | None = Field(default=None, max_length=16)
    recovery_code: str | None = Field(default=None, max_length=32)


class MfaVerifyRequest(BaseModel):
    mfa_challenge_token: str = Field(..., min_length=1, max_length=512)
    code: str | None = Field(default=None, max_length=16)
    recovery_code: str | None = Field(default=None, max_length=32)


def _is_single_host_mode() -> bool:
    return bool(settings.SINGLE_HOST_MODE and not settings.BASE_DOMAIN.strip())


def _require_active_tenant() -> TenantRecord:
    tenant_ctx = get_current_tenant()
    if tenant_ctx is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    tenant = get_tenant_by_id(tenant_ctx.tenant_id)
    if tenant is None or tenant.status == "deleted":
        raise HTTPException(status_code=404, detail="Tenant not found")
    if tenant.status == "suspended":
        raise HTTPException(status_code=403, detail="Tenant suspended")
    if tenant.status != "active":
        raise HTTPException(status_code=403, detail="Tenant is not active")
    return tenant


def _resolve_mfa_challenge_tenant(raw_token: str) -> TenantRecord:
    cleaned = (raw_token or "").strip()
    if not cleaned or not control_db_exists():
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")

    token_digest = hash_token(cleaned)
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM mfa_challenges WHERE token_hash = ?",
            (token_digest,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")

    tenant = get_tenant_by_id(row["tenant_id"])
    if tenant is None or tenant.status == "deleted":
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")
    if tenant.status == "suspended":
        raise HTTPException(status_code=403, detail="Tenant suspended")
    if tenant.status != "active":
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")
    return tenant


def _build_oidc_callback_uri(request: Request, tenant_slug: str, provider: str) -> str:
    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    if not base_domain and settings.APP_PUBLIC_URL and settings.APP_PUBLIC_URL.strip():
        public_base = validate_public_base_url(settings.APP_PUBLIC_URL)
        return f"{public_base}/auth/oidc/{provider}/callback"

    if settings.TRUST_PROXY_HEADERS:
        forwarded_host = extract_forwarded_host(request)
        if forwarded_host and is_host_allowed(normalize_host(forwarded_host)):
            if settings.PRODUCTION_MODE:
                scheme = "https"
            else:
                scheme = extract_forwarded_proto(request) or (
                    request.url.scheme.lower() if request.url.scheme else "https"
                )
            return f"{scheme}://{forwarded_host}/auth/oidc/{provider}/callback"

    host = (request.headers.get("host") or "").strip()
    if host:
        if settings.PRODUCTION_MODE:
            scheme = "https"
        elif settings.TRUST_PROXY_HEADERS:
            scheme = extract_forwarded_proto(request) or (
                request.url.scheme.lower() if request.url.scheme else "https"
            )
        else:
            scheme = request.url.scheme.lower() if request.url.scheme else "https"
        return f"{scheme}://{host}/auth/oidc/{provider}/callback"

    base_url = build_tenant_base_url(tenant_slug, request).rstrip("/")
    return f"{base_url}/auth/oidc/{provider}/callback"


def _oidc_error_response(status_code: int, detail: str) -> JSONResponse:
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    clear_oidc_flow_cookie(response)
    return response


@router.get("/mfa/status")
async def mfa_status(session: AuthenticatedSession = Depends(require_session)):
    """Return TOTP two-factor authentication status for the authenticated user."""
    status = get_totp_status(session.tenant_id, session.user_id)
    return {
        "enabled": status.enabled,
        "confirmed_at": status.confirmed_at,
        "recovery_codes_remaining": status.recovery_codes_remaining,
    }


@router.post("/mfa/totp/enroll")
async def totp_enroll(
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Generate or replace a pending encrypted TOTP secret for the current user."""
    client_ip = get_client_ip(request)
    try:
        with get_control_session(immediate=True) as conn:
            enrollment = enroll_totp(
                session.tenant_id,
                session.user_id,
                session.email,
                conn=conn,
            )
            record_audit_event(
                action="auth.totp_enrolled",
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="user",
                target_id=session.user_id,
                detail={"issuer": enrollment.issuer},
                ip_address=client_ip,
                conn=conn,
            )
    except TotpAlreadyEnabledError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SecretMasterKeyError as exc:
        logger.error("totp_enroll_master_key_error tenant_id=%s", session.tenant_id)
        raise HTTPException(
            status_code=503,
            detail="MFA encryption key is unavailable",
        ) from exc

    return {
        "secret": enrollment.secret,
        "otpauth_uri": enrollment.otpauth_uri,
        "issuer": enrollment.issuer,
    }


@router.post("/mfa/totp/confirm")
async def totp_confirm(
    payload: TotpConfirmRequest,
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Confirm a pending TOTP enrollment and return 8 single-use recovery codes once."""
    client_ip = get_client_ip(request)
    try:
        with get_control_session(immediate=True) as conn:
            recovery_codes = confirm_totp_enrollment(
                session.tenant_id,
                session.user_id,
                payload.code,
                conn=conn,
            )
            record_audit_event(
                action="auth.totp_confirmed",
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="user",
                target_id=session.user_id,
                detail={"recovery_codes_issued": len(recovery_codes)},
                ip_address=client_ip,
                conn=conn,
            )
    except TotpNotEnrolledError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TotpAlreadyEnabledError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TotpInvalidCodeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (SecretMasterKeyError, SecretDecryptionError) as exc:
        logger.error("totp_confirm_crypto_error tenant_id=%s", session.tenant_id)
        raise HTTPException(
            status_code=503,
            detail="MFA encryption key is unavailable",
        ) from exc

    return {
        "status": "enabled",
        "enabled": True,
        "recovery_codes": recovery_codes,
        "recovery_codes_remaining": len(recovery_codes),
    }


@router.post("/mfa/totp/disable")
async def totp_disable(
    payload: TotpDisableRequest,
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Disable TOTP after verifying current password and a valid TOTP or recovery code."""
    has_code = bool(payload.code and payload.code.strip())
    has_recovery = bool(payload.recovery_code and payload.recovery_code.strip())
    if not has_code and not has_recovery:
        raise HTTPException(
            status_code=400,
            detail="A TOTP code or recovery code is required to disable MFA",
        )

    client_ip = get_client_ip(request)
    with get_control_session() as conn:
        user_row = conn.execute(
            "SELECT password_hash FROM users WHERE id = ? AND tenant_id = ?",
            (session.user_id, session.tenant_id),
        ).fetchone()

    stored_hash = user_row["password_hash"] if user_row is not None else None
    if user_row is None or not verify_password(stored_hash, payload.password):
        raise HTTPException(status_code=401, detail="Invalid password")

    try:
        with get_control_session(immediate=True) as conn:
            method, revoked_other_sessions = disable_totp(
                session.tenant_id,
                session.user_id,
                code=payload.code,
                recovery_code=payload.recovery_code,
                keep_session_id=session.session_id,
                conn=conn,
            )
            record_audit_event(
                action="auth.totp_disabled",
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="user",
                target_id=session.user_id,
                detail={
                    "method": method,
                    "revoked_other_sessions": revoked_other_sessions,
                },
                ip_address=client_ip,
                conn=conn,
            )
    except TotpNotEnabledError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TotpInvalidCodeError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (SecretMasterKeyError, SecretDecryptionError) as exc:
        logger.error("totp_disable_crypto_error tenant_id=%s", session.tenant_id)
        raise HTTPException(
            status_code=503,
            detail="MFA encryption key is unavailable",
        ) from exc

    return {
        "status": "disabled",
        "enabled": False,
        "method": method,
        "revoked_other_sessions": revoked_other_sessions,
    }


@router.post("/mfa/verify")
async def mfa_verify(payload: MfaVerifyRequest, request: Request):
    """Complete a pending MFA login challenge using a TOTP or single-use recovery code."""
    client_ip = get_client_ip(request)
    if _is_single_host_mode():
        auth_rate_limiter.enforce_ip_and_email("mfa_verify", client_ip=client_ip)
        tenant = _resolve_mfa_challenge_tenant(payload.mfa_challenge_token)
    else:
        tenant = _require_active_tenant()
        auth_rate_limiter.enforce_ip_and_email("mfa_verify", client_ip=client_ip)

    has_code = bool(payload.code and payload.code.strip())
    has_recovery = bool(payload.recovery_code and payload.recovery_code.strip())
    if not has_code and not has_recovery:
        raise HTTPException(
            status_code=400,
            detail="A TOTP code or recovery code is required",
        )

    try:
        result = consume_mfa_challenge(
            payload.mfa_challenge_token,
            expected_tenant_id=tenant.id,
            code=payload.code,
            recovery_code=payload.recovery_code,
        )
    except (SecretMasterKeyError, SecretDecryptionError) as exc:
        logger.error("mfa_verify_crypto_error tenant_id=%s", tenant.id)
        raise HTTPException(
            status_code=503,
            detail="MFA encryption key is unavailable",
        ) from exc

    if not result.ok:
        record_audit_event(
            action="auth.mfa_failed",
            actor_type="user" if result.user_id else "anonymous",
            actor_id=result.user_id,
            tenant_id=tenant.id,
            target_type="mfa_challenge" if result.challenge_id else None,
            target_id=result.challenge_id,
            detail={"reason": result.reason, "locked": result.locked},
            ip_address=client_ip,
        )
        if result.reason == "max_attempts_exceeded":
            raise HTTPException(
                status_code=429,
                detail="Too many failed MFA attempts; please sign in again",
            )
        if result.reason == "invalid_code":
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication code",
            )
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired MFA challenge",
        )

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
            raise HTTPException(status_code=401, detail="Tenant is not active")

        user_row = conn.execute(
            """SELECT id, email, role, email_verified_at
               FROM users
               WHERE id = ? AND tenant_id = ?""",
            (result.user_id, tenant.id),
        ).fetchone()
        if user_row is None or user_row["email_verified_at"] is None:
            raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")

        created = create_session(tenant.id, user_row["id"], conn=conn)
        record_audit_event(
            action="auth.mfa_verified",
            actor_type="user",
            actor_id=user_row["id"],
            tenant_id=tenant.id,
            target_type="session",
            target_id=created.session_id,
            detail={"method": result.method},
            ip_address=client_ip,
            conn=conn,
        )

    response = JSONResponse(
        status_code=200,
        content={
            "status": "authenticated",
            "mfa_method": result.method,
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


@router.get("/oidc/providers")
async def oidc_providers():
    """List enabled and configured OIDC SSO providers for the active tenant host."""
    if not _is_single_host_mode():
        _require_active_tenant()
    return {
        "enabled": bool(settings.OIDC_ENABLED),
        "providers": list_configured_providers(),
    }


@router.get("/oidc/{provider}/start")
async def oidc_start(
    provider: str,
    request: Request,
    redirect: bool = Query(default=False),
    tenant_slug: str | None = Query(default=None, max_length=63),
):
    """Start an OIDC Authorization Code + PKCE (S256) flow bound to the host tenant."""
    if _is_single_host_mode() and tenant_slug and tenant_slug.strip():
        tenant = get_tenant_by_slug(tenant_slug.strip().lower())
        if tenant is None or tenant.status == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if tenant.status == "suspended":
            raise HTTPException(status_code=403, detail="Tenant suspended")
        if tenant.status != "active":
            raise HTTPException(status_code=403, detail="Tenant is not active")
    else:
        tenant = _require_active_tenant()
    client_ip = get_client_ip(request)
    auth_rate_limiter.enforce_ip_and_email("oidc_start", client_ip=client_ip)

    try:
        provider_config = get_provider_config(provider)
        redirect_uri = _build_oidc_callback_uri(request, tenant.slug, provider_config.provider)
        flow, signed_cookie, authorization_url = create_flow_state(
            tenant_id=tenant.id,
            provider_config=provider_config,
            redirect_uri=redirect_uri,
        )
    except OidcError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    if redirect:
        response: JSONResponse | RedirectResponse = RedirectResponse(
            url=authorization_url,
            status_code=302,
        )
    else:
        response = JSONResponse(
            status_code=200,
            content={
                "authorization_url": authorization_url,
                "state": flow.state,
                "provider": provider_config.provider,
            },
        )
    set_oidc_flow_cookie(response, signed_cookie)
    return response


@router.get("/oidc/{provider}/callback")
async def oidc_callback(
    provider: str,
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
):
    """Complete an OIDC callback: verify flow cookie, PKCE token exchange, RS256 ID token, and tenant user."""
    single_host = _is_single_host_mode()
    client_ip = get_client_ip(request)
    tenant: TenantRecord | None = None

    if not single_host:
        tenant = _require_active_tenant()
    auth_rate_limiter.enforce_ip_and_email("oidc_callback", client_ip=client_ip)

    try:
        provider_config = get_provider_config(provider)
    except OidcError as exc:
        return _oidc_error_response(exc.status_code, exc.detail)

    raw_cookie = request.cookies.get(OIDC_FLOW_COOKIE_NAME)

    if error:
        audit_tenant_id = tenant.id if tenant is not None else None
        if audit_tenant_id is None and raw_cookie and state:
            try:
                err_flow = verify_flow_cookie(
                    raw_cookie,
                    provider_config=provider_config,
                    expected_tenant_id=None,
                    expected_state=state,
                )
                audit_tenant_id = err_flow.tenant_id
            except OidcError:
                audit_tenant_id = None
        record_audit_event(
            action="auth.oidc_login_failed",
            actor_type="anonymous",
            tenant_id=audit_tenant_id,
            detail={"provider": provider_config.provider, "reason": "idp_error"},
            ip_address=client_ip,
        )
        return _oidc_error_response(401, "OIDC authentication was denied by the identity provider")

    try:
        flow = verify_flow_cookie(
            raw_cookie,
            provider_config=provider_config,
            expected_tenant_id=tenant.id if tenant is not None else None,
            expected_state=state,
        )
        if single_host:
            resolved_tenant = get_tenant_by_id(flow.tenant_id)
            if resolved_tenant is None or resolved_tenant.status == "deleted":
                return _oidc_error_response(404, "Tenant not found")
            if resolved_tenant.status == "suspended":
                return _oidc_error_response(403, "Tenant suspended")
            if resolved_tenant.status != "active":
                return _oidc_error_response(403, "Tenant is not active")
            tenant = resolved_tenant

        assert tenant is not None
        expected_redirect_uri = _build_oidc_callback_uri(
            request,
            tenant.slug,
            provider_config.provider,
        )
        if not hmac.compare_digest(flow.redirect_uri, expected_redirect_uri):
            raise OidcError(
                "OIDC callback URI does not match flow state",
                status_code=400,
                reason="redirect_uri_mismatch",
            )
        if not code or not code.strip():
            raise OidcError(
                "Missing authorization code",
                status_code=400,
                reason="missing_code",
            )

        token_payload = await exchange_code_for_tokens(
            provider_config=provider_config,
            code=code.strip(),
            redirect_uri=flow.redirect_uri,
            pkce_verifier=flow.pkce_verifier,
        )
        identity = await verify_id_token(
            token_payload["id_token"],
            provider_config=provider_config,
            expected_nonce=flow.nonce,
        )
    except OidcError as exc:
        record_audit_event(
            action="auth.oidc_login_failed",
            actor_type="anonymous",
            tenant_id=tenant.id if tenant is not None else None,
            detail={"provider": provider_config.provider, "reason": exc.reason},
            ip_address=client_ip,
        )
        return _oidc_error_response(exc.status_code, exc.detail)

    now_str = format_utc(utc_now())
    failure_status: int | None = None
    failure_detail: str = ""
    mfa_challenge = None
    created_session = None
    resolved_user: dict[str, str] | None = None

    with get_control_session(immediate=True) as conn:
        status_row = conn.execute(
            "SELECT status FROM tenants WHERE id = ?",
            (tenant.id,),
        ).fetchone()
        if status_row is None or status_row["status"] == "deleted":
            failure_status = 404
            failure_detail = "Tenant not found"
        elif status_row["status"] == "suspended":
            failure_status = 403
            failure_detail = "Tenant suspended"
        elif status_row["status"] != "active":
            failure_status = 403
            failure_detail = "Tenant is not active"
        else:
            linked_row = conn.execute(
                """SELECT
                       oi.id AS oidc_id,
                       oi.email AS oidc_email,
                       u.id AS user_id,
                       u.email AS user_email,
                       u.role AS user_role,
                       u.email_verified_at AS email_verified_at
                   FROM user_oidc_identities oi
                   JOIN users u ON u.id = oi.user_id AND u.tenant_id = oi.tenant_id
                   WHERE oi.tenant_id = ? AND oi.provider = ? AND oi.subject = ?""",
                (tenant.id, provider_config.provider, identity.subject),
            ).fetchone()

            if linked_row is not None:
                if linked_row["email_verified_at"] is None:
                    record_audit_event(
                        action="auth.oidc_login_failed",
                        actor_type="user",
                        actor_id=linked_row["user_id"],
                        tenant_id=tenant.id,
                        target_type="user",
                        target_id=linked_row["user_id"],
                        detail={
                            "provider": provider_config.provider,
                            "reason": "local_email_unverified",
                        },
                        ip_address=client_ip,
                        conn=conn,
                    )
                    failure_status = 403
                    failure_detail = "Account email must be verified before signing in with SSO"
                else:
                    if linked_row["oidc_email"] != identity.email:
                        conn.execute(
                            """UPDATE user_oidc_identities
                               SET email = ?, updated_at = ?
                               WHERE id = ?""",
                            (identity.email, now_str, linked_row["oidc_id"]),
                        )
                    resolved_user = {
                        "id": linked_row["user_id"],
                        "email": linked_row["user_email"],
                        "role": linked_row["user_role"],
                    }
            else:
                user_row = conn.execute(
                    """SELECT id, email, role, email_verified_at
                       FROM users
                       WHERE tenant_id = ? AND email = ?""",
                    (tenant.id, identity.email),
                ).fetchone()
                if user_row is None:
                    record_audit_event(
                        action="auth.oidc_login_failed",
                        actor_type="anonymous",
                        tenant_id=tenant.id,
                        detail={
                            "provider": provider_config.provider,
                            "reason": "user_not_found",
                        },
                        ip_address=client_ip,
                        conn=conn,
                    )
                    failure_status = 403
                    failure_detail = (
                        "No account exists in this workspace for that email; "
                        "ask your workspace owner or sign up first"
                    )
                elif user_row["email_verified_at"] is None or not identity.email_verified:
                    record_audit_event(
                        action="auth.oidc_login_failed",
                        actor_type="user",
                        actor_id=user_row["id"],
                        tenant_id=tenant.id,
                        target_type="user",
                        target_id=user_row["id"],
                        detail={
                            "provider": provider_config.provider,
                            "reason": "local_email_unverified",
                        },
                        ip_address=client_ip,
                        conn=conn,
                    )
                    failure_status = 403
                    failure_detail = "Account email must be verified before linking SSO"
                else:
                    oidc_id = f"oid_{uuid.uuid4().hex[:16]}"
                    conn.execute(
                        """INSERT INTO user_oidc_identities
                           (id, tenant_id, user_id, provider, subject, email, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            oidc_id,
                            tenant.id,
                            user_row["id"],
                            provider_config.provider,
                            identity.subject,
                            identity.email,
                            now_str,
                            now_str,
                        ),
                    )
                    record_audit_event(
                        action="auth.oidc_identity_linked",
                        actor_type="user",
                        actor_id=user_row["id"],
                        tenant_id=tenant.id,
                        target_type="user_oidc_identity",
                        target_id=oidc_id,
                        detail={"provider": provider_config.provider},
                        ip_address=client_ip,
                        conn=conn,
                    )
                    resolved_user = {
                        "id": user_row["id"],
                        "email": user_row["email"],
                        "role": user_row["role"],
                    }

            if resolved_user is not None:
                if is_totp_enabled(tenant.id, resolved_user["id"], conn=conn):
                    mfa_challenge = create_mfa_challenge(
                        tenant.id,
                        resolved_user["id"],
                        conn=conn,
                    )
                    record_audit_event(
                        action="auth.oidc_login_succeeded",
                        actor_type="user",
                        actor_id=resolved_user["id"],
                        tenant_id=tenant.id,
                        target_type="mfa_challenge",
                        target_id=mfa_challenge.challenge_id,
                        detail={
                            "provider": provider_config.provider,
                            "mfa_required": True,
                        },
                        ip_address=client_ip,
                        conn=conn,
                    )
                else:
                    created_session = create_session(
                        tenant.id,
                        resolved_user["id"],
                        conn=conn,
                    )
                    record_audit_event(
                        action="auth.oidc_login_succeeded",
                        actor_type="user",
                        actor_id=resolved_user["id"],
                        tenant_id=tenant.id,
                        target_type="session",
                        target_id=created_session.session_id,
                        detail={
                            "provider": provider_config.provider,
                            "mfa_required": False,
                        },
                        ip_address=client_ip,
                        conn=conn,
                    )

    if failure_status is not None:
        return _oidc_error_response(failure_status, failure_detail)

    if mfa_challenge is not None:
        response = JSONResponse(
            status_code=200,
            content={
                "status": "mfa_required",
                "mfa_required": True,
                "mfa_challenge_token": mfa_challenge.raw_token,
                "expires_in_seconds": mfa_challenge.expires_in_seconds,
                "provider": provider_config.provider,
            },
        )
        clear_oidc_flow_cookie(response)
        return response

    if created_session is None or resolved_user is None:
        return _oidc_error_response(500, "Failed to establish OIDC session")
    response = JSONResponse(
        status_code=200,
        content={
            "status": "authenticated",
            "provider": provider_config.provider,
            "user": {
                "id": resolved_user["id"],
                "email": resolved_user["email"],
                "role": resolved_user["role"],
                "tenant_id": tenant.id,
                "tenant_slug": tenant.slug,
            },
            "csrf_token": created_session.csrf_token,
        },
    )
    clear_oidc_flow_cookie(response)
    set_session_cookie(response, request, created_session.raw_token)
    return response
