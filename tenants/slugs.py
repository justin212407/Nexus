"""Tenant slug and identifier validation rules."""

import re

from tenants.errors import InvalidTenantSlugError, TenantNotFoundError

RESERVED_SLUGS: frozenset[str] = frozenset(
    {
        "www",
        "app",
        "admin",
        "api",
        "auth",
        "mail",
        "status",
        "support",
        "docs",
        "billing",
        "signup",
        "login",
        "demo",
        "static",
        "cdn",
        "assets",
        "webhook",
        "internal",
    }
)

_SLUG_MIN_LENGTH = 3
_SLUG_MAX_LENGTH = 63
_SLUG_PATTERN = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])\Z")

# Strict identifier format: prevents '/', '\', '..', leading dots, spaces, and NUL bytes.
_TENANT_ID_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


def validate_slug(slug: str) -> str:
    """Validate a tenant subdomain slug and reject reserved names."""
    if not isinstance(slug, str):
        raise InvalidTenantSlugError("Tenant slug must be a string")

    if len(slug) < _SLUG_MIN_LENGTH or len(slug) > _SLUG_MAX_LENGTH:
        raise InvalidTenantSlugError(
            f"Tenant slug must be between {_SLUG_MIN_LENGTH} and {_SLUG_MAX_LENGTH} characters"
        )

    if "--" in slug or not _SLUG_PATTERN.fullmatch(slug):
        raise InvalidTenantSlugError(
            "Tenant slug must contain only lowercase ASCII letters, digits, and single internal hyphens"
        )

    if slug in RESERVED_SLUGS:
        raise InvalidTenantSlugError(f"Tenant slug '{slug}' is reserved")

    return slug


def is_valid_slug(slug: str) -> bool:
    """Return True when slug passes format and reserved-slug validation."""
    try:
        validate_slug(slug)
        return True
    except InvalidTenantSlugError:
        return False


def validate_tenant_id(tenant_id: str) -> str:
    """Validate a tenant ID before using it in any database lookup or filesystem path."""
    if not isinstance(tenant_id, str) or not _TENANT_ID_PATTERN.fullmatch(tenant_id):
        raise TenantNotFoundError("Invalid tenant identifier")
    return tenant_id
