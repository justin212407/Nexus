"""Reusable FastAPI authentication and CSRF dependencies."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from auth.csrf import validate_csrf_token, verify_same_origin
from auth.sessions import AuthenticatedSession, validate_session_token
from config import settings
from tenants.context import get_current_tenant
from tenants.service import USABLE_TENANT_STATUSES


def _request_tenant_context(request: Request):
    ctx = get_current_tenant()
    if ctx is not None:
        return ctx
    return getattr(request.state, "tenant", None)


def get_optional_session(request: Request) -> AuthenticatedSession | None:
    """Return the validated session bound to the request's host tenant, or None."""
    raw_token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not raw_token:
        return None

    tenant_ctx = _request_tenant_context(request)
    if tenant_ctx is None or not tenant_ctx.tenant_id:
        return None

    if tenant_ctx.status is not None and tenant_ctx.status not in USABLE_TENANT_STATUSES:
        return None

    return validate_session_token(
        raw_token,
        expected_tenant_id=tenant_ctx.tenant_id,
    )


def require_session(request: Request) -> AuthenticatedSession:
    """Require an authenticated session matching the request's resolved host tenant."""
    tenant_ctx = _request_tenant_context(request)
    if tenant_ctx is None or not tenant_ctx.tenant_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    if tenant_ctx.status == "suspended":
        raise HTTPException(status_code=403, detail="Tenant suspended")
    if tenant_ctx.status is not None and tenant_ctx.status not in USABLE_TENANT_STATUSES:
        raise HTTPException(status_code=404, detail="Tenant not found")

    raw_token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    session = validate_session_token(
        raw_token,
        expected_tenant_id=tenant_ctx.tenant_id,
    )
    if session is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    return session


def require_csrf(
    request: Request,
    session: AuthenticatedSession = Depends(require_session),
) -> AuthenticatedSession:
    """Verify Origin/Referer matches host origin and X-CSRF-Token matches session."""
    verify_same_origin(request)
    validate_csrf_token(request, session.csrf_token)
    return session
