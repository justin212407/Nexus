"""Pure ASGI middleware that binds tenant context from Host or single-host session."""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse

from auth.sessions import hash_token, parse_utc, utc_now
from config import settings
from db.control import (
    DATABASE_OPERATIONAL_ERRORS,
    control_db_exists,
    get_control_session,
    is_postgres_control_db,
)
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
_PATH_WEBHOOK_PREFIX = "/webhook/intercom/"


def _is_admin_path(path: str) -> bool:
    return path == "/admin" or path.startswith("/admin/")


def _is_path_scoped_webhook(path: str) -> bool:
    return path.startswith(_PATH_WEBHOOK_PREFIX) and len(path) > len(_PATH_WEBHOOK_PREFIX)


def _configured_base_domain() -> str:
    return settings.BASE_DOMAIN.strip().lower().rstrip(".")


def _is_single_host_mode(base_domain: str) -> bool:
    return bool(settings.SINGLE_HOST_MODE and not base_domain)


def _configured_admin_host(base_domain: str) -> str:
    if not base_domain:
        return ""
    admin_sub = (
        (settings.ADMIN_SUBDOMAIN or "admin").strip().lower().rstrip(".") or "admin"
    )
    return f"{admin_sub}.{base_domain}"


def _extract_session_cookie(scope) -> str | None:
    raw_cookie_header = Headers(scope=scope).get("cookie")
    if not raw_cookie_header:
        return None
    cookies = cookie_parser(raw_cookie_header)
    token = cookies.get(settings.SESSION_COOKIE_NAME)
    if not token or not token.strip():
        return None
    return token.strip()


def _resolve_tenant_context_from_session(raw_token: str | None) -> TenantContext | None:
    """Resolve an active tenant context from a valid, non-revoked session cookie."""
    if not raw_token or not control_db_exists():
        return None

    token_digest = hash_token(raw_token)
    now = utc_now()

    with get_control_session() as conn:
        row = conn.execute(
            """SELECT
                   s.expires_at AS expires_at,
                   s.revoked_at AS revoked_at,
                   u.email_verified_at AS email_verified_at,
                   t.id AS tenant_id,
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
    try:
        if parse_utc(row["expires_at"]) <= now:
            return None
    except ValueError:
        return None
    if row["email_verified_at"] is None:
        return None
    if row["tenant_status"] not in USABLE_TENANT_STATUSES:
        return None

    return TenantContext(
        tenant_id=row["tenant_id"],
        slug=row["tenant_slug"],
        status=row["tenant_status"],
        db_path=tenant_db_path(row["tenant_id"]),
    )


class TenantContextMiddleware:
    """Resolve the active tenant from Host (or session in single-host mode) and bind it."""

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
        single_host = _is_single_host_mode(base_domain)
        admin_host = _configured_admin_host(base_domain)
        multi_tenant = bool(base_domain or settings.PRODUCTION_MODE)
        is_admin_route = _is_admin_path(path)

        tenant = None
        ctx: TenantContext | None = None
        if single_host:
            if is_admin_route:
                scope.setdefault("state", {})["host_kind"] = "admin"
            elif _is_path_scoped_webhook(path):
                scope.setdefault("state", {})["host_kind"] = "single_host"
            else:
                scope.setdefault("state", {})["host_kind"] = "single_host"
                raw_token = _extract_session_cookie(scope)
                if raw_token:
                    try:
                        ctx = _resolve_tenant_context_from_session(raw_token)
                    except DATABASE_OPERATIONAL_ERRORS:
                        if is_postgres_control_db():
                            response = JSONResponse(
                                {"detail": "Database temporarily unavailable"},
                                status_code=503,
                            )
                            await response(scope, receive, send)
                            return
                        ctx = None
        elif multi_tenant:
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

        if ctx is None and tenant is not None:
            ctx = TenantContext(
                tenant_id=tenant.id,
                slug=tenant.slug,
                status=tenant.status,
                db_path=tenant_db_path(tenant.id),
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
