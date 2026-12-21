"""Tenant errors, slug validation, context management, lifecycle, and middleware."""

from tenants.context import (
    TenantContext,
    clear_tenant_context,
    get_current_tenant,
    require_current_tenant,
    reset_current_tenant,
    set_current_tenant,
    tenant_context,
)
from tenants.errors import (
    InvalidTenantSlugError,
    TenantContextError,
    TenantError,
    TenantNotFoundError,
    TenantStatusError,
)
from tenants.slugs import (
    RESERVED_SLUGS,
    is_valid_slug,
    validate_slug,
    validate_tenant_id,
)

__all__ = [
    "InvalidTenantSlugError",
    "RESERVED_SLUGS",
    "TenantContext",
    "TenantContextError",
    "TenantError",
    "TenantNotFoundError",
    "TenantStatusError",
    "clear_tenant_context",
    "get_current_tenant",
    "is_valid_slug",
    "require_current_tenant",
    "reset_current_tenant",
    "set_current_tenant",
    "tenant_context",
    "validate_slug",
    "validate_tenant_id",
]
