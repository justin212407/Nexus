"""Pure ASGI middleware that binds tenant context from the request Host header."""

from __future__ import annotations

import sqlite3

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from config import settings
from security.hosts import normalize_host
from tenants.context import (
    TenantContext,
    reset_current_tenant,
    set_current_tenant,
)
from tenants.errors import (
    TenantContextError,
    TenantNotFoundError,
    TenantStatusError,
)
from tenants.service import (
    USABLE_TENANT_STATUSES,
    get_tenant_by_slug,
    resolve_tenant_for_host,
    tenant_db_path,
)

_TENANT_SKIP_PATHS = frozenset({"/health", "/ready"})


class TenantContextMiddleware:
    """Resolve the active tenant from Host and bind it for the request lifecycle."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in _TENANT_SKIP_PATHS:
            token = set_current_tenant(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_current_tenant(token)
            return

        host = normalize_host(Headers(scope=scope).get("host"))
        multi_tenant = bool(settings.BASE_DOMAIN.strip() or settings.PRODUCTION_MODE)

        tenant = None
        try:
            if multi_tenant:
                tenant = resolve_tenant_for_host(host)
            else:
                tenant = resolve_tenant_for_host(host)
                if tenant is None:
                    tenant = get_tenant_by_slug(settings.DEFAULT_TENANT_SLUG)
        except sqlite3.OperationalError:
            tenant = None

        if tenant is not None and tenant.status not in USABLE_TENANT_STATUSES:
            status_code = 403 if tenant.status == "suspended" else 404
            detail = (
                "Tenant suspended"
                if tenant.status == "suspended"
                else "Tenant not found"
            )
            response = JSONResponse({"detail": detail}, status_code=status_code)
            await response(scope, receive, send)
            return

        ctx = (
            TenantContext(
                tenant_id=tenant.id,
                slug=tenant.slug,
                status=tenant.status,
                db_path=tenant_db_path(tenant.id),
            )
            if tenant is not None
            else None
        )
        scope.setdefault("state", {})["tenant"] = ctx
        token = set_current_tenant(ctx)
        response_started = False

        async def tracked_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except TenantStatusError:
            if response_started:
                raise
            response = JSONResponse({"detail": "Tenant unavailable"}, status_code=403)
            await response(scope, receive, send)
        except (TenantContextError, TenantNotFoundError):
            if response_started:
                raise
            response = JSONResponse({"detail": "Tenant not found"}, status_code=404)
            await response(scope, receive, send)
        finally:
            reset_current_tenant(token)
