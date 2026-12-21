"""Platform admin authentication and tenant management HTTP routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from admin.auth import (
    AuthenticatedAdminSession,
    authenticate_platform_admin,
    clear_admin_session_cookie,
    enforce_admin_host,
    require_platform_admin,
    require_platform_admin_csrf,
    revoke_admin_session,
    set_admin_session_cookie,
)
from admin.service import (
    activate_tenant,
    delete_tenant_as_admin,
    export_tenant_data,
    list_all_tenants,
    suspend_tenant,
)
from auth.audit import record_audit_event
from auth.rate_limit import get_client_ip
from db.control import get_control_session
from tenants.errors import TenantNotFoundError, TenantStatusError

router = APIRouter(prefix="/admin", tags=["admin"])


class AdminLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=256)


@router.post("/login")
async def admin_login(payload: AdminLoginRequest, request: Request):
    """Authenticate a platform admin on the admin host and issue a host-only cookie."""
    enforce_admin_host(request)
    client_ip = get_client_ip(request)
    admin_record, created = authenticate_platform_admin(
        payload.email,
        payload.password,
        client_ip=client_ip,
    )

    response = JSONResponse(
        status_code=200,
        content={
            "status": "authenticated",
            "admin": {
                "id": admin_record.id,
                "email": admin_record.email,
                "status": admin_record.status,
            },
            "csrf_token": created.csrf_token,
        },
    )
    set_admin_session_cookie(response, request, created.raw_token)
    return response


@router.post("/logout")
async def admin_logout(
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin_csrf),
):
    """Revoke the current platform admin session and clear its host-only cookie."""
    client_ip = get_client_ip(request)
    with get_control_session(immediate=True) as conn:
        revoke_admin_session(session.session_id, admin_id=session.admin_id, conn=conn)
        record_audit_event(
            action="admin.logout",
            actor_type="platform_admin",
            actor_id=session.admin_id,
            target_type="admin_session",
            target_id=session.session_id,
            ip_address=client_ip,
            conn=conn,
        )

    response = JSONResponse(status_code=200, content={"status": "logged_out"})
    clear_admin_session_cookie(response, request)
    return response


@router.get("/me")
async def admin_me(
    session: AuthenticatedAdminSession = Depends(require_platform_admin),
):
    """Return the authenticated platform admin profile."""
    return {
        "id": session.admin_id,
        "email": session.email,
        "csrf_token": session.csrf_token,
    }


@router.get("/tenants")
async def admin_list_tenants(
    include_deleted: bool = Query(default=True),
    session: AuthenticatedAdminSession = Depends(require_platform_admin),
):
    """List tenants registered in the control database."""
    return {"tenants": list_all_tenants(include_deleted=include_deleted)}


@router.post("/tenants/{tenant_id}/suspend")
async def admin_suspend_tenant(
    tenant_id: str,
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin_csrf),
):
    """Suspend a tenant and revoke all of its active user sessions."""
    try:
        return suspend_tenant(
            tenant_id,
            admin_id=session.admin_id,
            ip_address=get_client_ip(request),
        )
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TenantStatusError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/tenants/{tenant_id}/activate")
async def admin_activate_tenant(
    tenant_id: str,
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin_csrf),
):
    """Activate a pending or suspended tenant."""
    try:
        return activate_tenant(
            tenant_id,
            admin_id=session.admin_id,
            ip_address=get_client_ip(request),
        )
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TenantStatusError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/tenants/{tenant_id}/export")
async def admin_export_tenant(
    tenant_id: str,
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin),
):
    """Export only the requested tenant's control record and incident/review tables."""
    try:
        return export_tenant_data(
            tenant_id,
            admin_id=session.admin_id,
            ip_address=get_client_ip(request),
        )
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/tenants/{tenant_id}")
async def admin_delete_tenant(
    tenant_id: str,
    request: Request,
    session: AuthenticatedAdminSession = Depends(require_platform_admin_csrf),
):
    """Revoke tenant sessions and archive-delete only the requested tenant."""
    try:
        return delete_tenant_as_admin(
            tenant_id,
            admin_id=session.admin_id,
            ip_address=get_client_ip(request),
        )
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TenantStatusError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
