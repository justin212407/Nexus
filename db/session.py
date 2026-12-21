"""Per-tenant SQLite session routing and startup database initialization."""

import sqlite3
from contextlib import contextmanager
from typing import Generator

from config import settings
from db.control import get_control_session, init_control_db
from db.migrations import migrate_all_tenants
from tenants.context import require_current_tenant
from tenants.errors import TenantNotFoundError, TenantStatusError
from tenants.service import (
    USABLE_TENANT_STATUSES,
    ensure_default_tenant,
    get_tenant_by_id,
    tenant_db_path,
)
from tenants.slugs import validate_tenant_id


def init_db() -> dict:
    """Initialize control DB, migrate existing tenants, and ensure default local tenant."""
    control_result = init_control_db()
    tenant_results = migrate_all_tenants()

    if not settings.PRODUCTION_MODE and not settings.BASE_DOMAIN.strip():
        default_tenant = ensure_default_tenant()
        if default_tenant.id not in tenant_results:
            from db.migrations import migrate_tenant_db

            tenant_results[default_tenant.id] = migrate_tenant_db(
                tenant_db_path(default_tenant.id),
                tenant_id=default_tenant.id,
            )

    return {
        "control": control_result,
        "tenants": tenant_results,
    }


def _resolve_active_tenant_db_path():
    ctx = require_current_tenant()
    tenant_id = validate_tenant_id(ctx.tenant_id)

    tenant = get_tenant_by_id(tenant_id)
    if tenant is None:
        raise TenantNotFoundError(f"Unknown tenant: {tenant_id}")

    if tenant.status not in USABLE_TENANT_STATUSES:
        raise TenantStatusError(
            f"Tenant '{tenant.id}' is not accessible (status={tenant.status})"
        )

    db_path = tenant_db_path(tenant.id)
    if not db_path.exists():
        raise TenantNotFoundError(
            f"Database file does not exist for tenant '{tenant.id}'"
        )

    return db_path


@contextmanager
def get_session() -> Generator[sqlite3.Connection, None, None]:
    """Open a transactional SQLite connection for the active tenant in context.

    Refuses to open any database when tenant context is missing, unknown,
    suspended, deleted, or missing its provisioned database file.
    """
    db_path = _resolve_active_tenant_db_path()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_db():
    """SQLAlchemy-style generator that wraps get_session for compatibility."""
    with get_session() as conn:
        yield conn


__all__ = [
    "get_control_session",
    "get_db",
    "get_session",
    "init_control_db",
    "init_db",
]
