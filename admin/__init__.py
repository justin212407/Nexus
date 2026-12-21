"""Platform admin authentication and tenant management services."""

from admin.auth import (
    AuthenticatedAdminSession,
    CreatedAdminSession,
    PlatformAdminRecord,
    admin_hostname,
    authenticate_platform_admin,
    clear_admin_session_cookie,
    create_admin_session,
    create_platform_admin,
    enforce_admin_host,
    require_platform_admin,
    require_platform_admin_csrf,
    revoke_admin_session,
    revoke_all_admin_sessions,
    set_admin_session_cookie,
    validate_admin_session_token,
)
from admin.service import (
    activate_tenant,
    delete_tenant_as_admin,
    export_tenant_data,
    list_all_tenants,
    suspend_tenant,
)

__all__ = [
    "AuthenticatedAdminSession",
    "CreatedAdminSession",
    "PlatformAdminRecord",
    "activate_tenant",
    "admin_hostname",
    "authenticate_platform_admin",
    "clear_admin_session_cookie",
    "create_admin_session",
    "create_platform_admin",
    "delete_tenant_as_admin",
    "enforce_admin_host",
    "export_tenant_data",
    "list_all_tenants",
    "require_platform_admin",
    "require_platform_admin_csrf",
    "revoke_admin_session",
    "revoke_all_admin_sessions",
    "set_admin_session_cookie",
    "suspend_tenant",
    "validate_admin_session_token",
]
