"""Domain exceptions for tenant isolation and lifecycle enforcement."""


class TenantError(Exception):
    """Base exception for tenant-related failures."""


class TenantContextError(TenantError):
    """Raised when a tenant database operation runs without tenant context."""


class TenantNotFoundError(TenantError):
    """Raised when a tenant ID is invalid, unknown, or its database is missing."""


class TenantStatusError(TenantError):
    """Raised when a tenant's lifecycle status forbids the requested operation."""


class InvalidTenantSlugError(TenantError, ValueError):
    """Raised when a tenant slug violates format rules or is reserved."""
