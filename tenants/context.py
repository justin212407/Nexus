"""Request- and task-scoped tenant context backed by contextvars."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Generator

from tenants.errors import TenantContextError


@dataclass(frozen=True)
class TenantContext:
    """Immutable active tenant descriptor bound to the current execution context."""

    tenant_id: str
    slug: str | None = None
    status: str | None = None
    db_path: Path | None = None


_current_tenant: ContextVar[TenantContext | None] = ContextVar(
    "current_tenant",
    default=None,
)


def _coerce_context(tenant: TenantContext | str | None) -> TenantContext | None:
    if tenant is None or isinstance(tenant, TenantContext):
        return tenant
    if isinstance(tenant, str):
        return TenantContext(tenant_id=tenant)
    raise TypeError(f"Unsupported tenant context value: {type(tenant).__name__}")


def get_current_tenant() -> TenantContext | None:
    """Return the active TenantContext, or None when unset."""
    return _current_tenant.get()


def require_current_tenant() -> TenantContext:
    """Return the active TenantContext or raise TenantContextError if unset."""
    current = _current_tenant.get()
    if current is None or not current.tenant_id:
        raise TenantContextError(
            "Tenant context is required before opening a tenant database"
        )
    return current


def set_current_tenant(tenant: TenantContext | str | None) -> Token:
    """Bind the active tenant in the current context and return a reset token."""
    return _current_tenant.set(_coerce_context(tenant))


def reset_current_tenant(token: Token) -> None:
    """Restore the tenant context to the state captured by token."""
    _current_tenant.reset(token)


def clear_tenant_context() -> None:
    """Clear the active tenant in the current context."""
    _current_tenant.set(None)


@contextmanager
def tenant_context(tenant: TenantContext | str) -> Generator[TenantContext, None, None]:
    """Temporarily bind a tenant context and always restore the previous value."""
    ctx = _coerce_context(tenant)
    if ctx is None:
        raise TenantContextError("tenant_context requires a non-empty tenant")
    token = _current_tenant.set(ctx)
    try:
        yield ctx
    finally:
        _current_tenant.reset(token)
