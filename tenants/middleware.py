"""Pure ASGI middleware that binds tenant context from the request Host header."""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from config import settings
from db.control import DATABASE_OPERATIONAL_ERRORS, is_postgres_control_db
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

_TENANT_SKIP_PATHS = frozenset({"/health", "/ready", "/internal/caddy/allow"})


def _is_admin_path(path: str) -> bool:
    return path == "/admin" or path.startswith("/admin/")


def _configured_base_domain() -> str:
    return settings.BASE_DOMAIN.strip().lower().rstrip(".")


def _configured_admin_host(base_domain: str) -> str:
    if not base_domain:
        return ""
    admin_sub = (
        (settings.ADMIN_SUBDOMAIN or "admin").strip().lower().rstrip(".") or "admin"
    )
    return f"{admin_sub}.{base_domain}"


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
            scope.setdefault("state", {})["tenant"] = None
            token = set_current_tenant(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_current_tenant(token)
            return

        host = normalize_host(Headers(scope=scope).get("host"))
        base_domain = _configured_base_domain()
        admin_host = _configured_admin_host(base_domain)
        multi_tenant = bool(base_domain or settings.PRODUCTION_MODE)
        is_admin_route = _is_admin_path(path)

        tenant = None
        if multi_tenant:
            if admin_host and host == admin_host:
                if not is_admin_route:
                    response = JSONResponse({"detail": "Not Found"}, status_code=404)
                    await response(scope, receive, send)
                    return
                scope.setdefault("state", {})["host_kind"] = "admin"
            elif is_admin_route:
                response = JSONResponse({"detail": "Not Found"}, status_code=404)
                await response(scope, receive, send)
                return
            elif base_domain and host in (base_domain, f"www.{base_domain}"):
                scope.setdefault("state", {})["host_kind"] = "apex"
            else:
                try:
                    tenant = resolve_tenant_for_host(host)
                except DATABASE_OPERATIONAL_ERRORS:
                    if is_postgres_control_db():
                        response = JSONResponse(
                            {"detail": "Database temporarily unavailable"},
                            status_code=503,
                        )
                        await response(scope, receive, send)
                        return
                    tenant = None

                if tenant is None or tenant.status not in USABLE_TENANT_STATUSES:
                    response = JSONResponse(
                        {"detail": "Tenant not found"},
                        status_code=404,
                    )
                    await response(scope, receive, send)
                    return
                scope.setdefault("state", {})["host_kind"] = "tenant"
        else:
            if is_admin_route:
                scope.setdefault("state", {})["host_kind"] = "admin"
            else:
                try:
                    tenant = resolve_tenant_for_host(host)
                    if tenant is None:
                        tenant = get_tenant_by_slug(settings.DEFAULT_TENANT_SLUG)
                except DATABASE_OPERATIONAL_ERRORS:
                    if is_postgres_control_db():
                        response = JSONResponse(
                            {"detail": "Database temporarily unavailable"},
                            status_code=503,
                        )
                        await response(scope, receive, send)
                        return
                    tenant = None

                if tenant is not None and tenant.status not in USABLE_TENANT_STATUSES:
                    response = JSONResponse(
                        {"detail": "Tenant not found"},
                        status_code=404,
                    )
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
        except (TenantStatusError, TenantContextError, TenantNotFoundError):
            if response_started:
                raise
            response = JSONResponse({"detail": "Tenant not found"}, status_code=404)
            await response(scope, receive, send)
        finally:
            reset_current_tenant(token)
