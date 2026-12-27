"""Per-tenant session routing (SQLite or PostgreSQL schemas) and DB startup."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from typing import Any, Generator

from config import settings
from db.control import (
    get_control_session,
    init_control_db,
    is_postgres_tenant_db,
    postgres_tenant_database_url,
    sqlite_path_from_url,
)
from db.migrations import migrate_all_tenants
from db.postgres import (
    open_postgres_connection,
    postgres_tenant_schema,
    quote_pg_identifier,
)
from tenants.context import require_current_tenant
from tenants.errors import TenantNotFoundError, TenantStatusError
from tenants.service import (
    USABLE_TENANT_STATUSES,
    ensure_default_tenant,
    get_tenant_by_id,
    tenant_db_path,
)
from tenants.slugs import validate_tenant_id

logger = logging.getLogger("nexus.db")


def _import_legacy_database_if_needed(default_tenant_id: str) -> int:
    """Copy legacy single-tenant SQLite rows into an empty default tenant DB.

    When upgrading an existing single-tenant local installation, ``DATABASE_URL``
    may hold prior incidents, reviews, and review actions. Copy them idempotently
    once into the default tenant DB when that DB has no incidents yet, leaving
    the original file untouched for safe rollback.
    """
    if is_postgres_tenant_db():
        return 0

    raw_url = (settings.DATABASE_URL or "").strip()
    if not raw_url:
        return 0
    try:
        legacy_path = sqlite_path_from_url(raw_url).resolve()
    except ValueError:
        return 0

    target_path = tenant_db_path(default_tenant_id).resolve()
    if not legacy_path.exists() or legacy_path == target_path:
        return 0

    src = sqlite3.connect(f"{legacy_path.as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = sqlite3.connect(target_path)
    dst.execute("PRAGMA busy_timeout=5000")
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA foreign_keys=ON")
    try:
        existing_count = dst.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        if existing_count > 0:
            return 0

        src_tables = {
            row[0]
            for row in src.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "incidents" not in src_tables:
            return 0

        incidents = src.execute(
            """SELECT ticket_id, customer_email, root_cause, confidence_pct,
                      severity, affected_service, linear_issue_id, signals_used,
                      brief_json, dispatched, resolved_at, created_at
               FROM incidents
               ORDER BY id ASC"""
        ).fetchall()
        if not incidents:
            return 0

        for row in incidents:
            dst.execute(
                """INSERT OR IGNORE INTO incidents
                   (ticket_id, customer_email, root_cause, confidence_pct,
                    severity, affected_service, linear_issue_id, signals_used,
                    brief_json, dispatched, resolved_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                tuple(row),
            )

        if "ticket_reviews" in src_tables:
            reviews = src.execute(
                """SELECT ticket_id, environment, message_body, received_at, resolved_at
                   FROM ticket_reviews"""
            ).fetchall()
            for row in reviews:
                dst.execute(
                    """INSERT OR IGNORE INTO ticket_reviews
                       (ticket_id, environment, message_body, received_at, resolved_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    tuple(row),
                )

        if "review_actions" in src_tables:
            actions = src.execute(
                """SELECT request_id, ticket_id, action, content, destination, created_at
                   FROM review_actions"""
            ).fetchall()
            for row in actions:
                dst.execute(
                    """INSERT OR IGNORE INTO review_actions
                       (request_id, ticket_id, action, content, destination, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    tuple(row),
                )

        dst.commit()
        logger.info(
            "legacy_database_imported tenant_id=%s incidents=%d",
            default_tenant_id,
            len(incidents),
        )
        return len(incidents)
    except Exception:
        dst.rollback()
        raise
    finally:
        src.close()
        dst.close()


def init_db() -> dict:
    """Initialize control DB, migrate existing tenants, and ensure default local tenant."""
    control_result = init_control_db()
    tenant_results = migrate_all_tenants()

    if not settings.PRODUCTION_MODE and not settings.BASE_DOMAIN.strip():
        default_tenant = ensure_default_tenant()
        if default_tenant.id not in tenant_results:
            from db.migrations import migrate_tenant_db

            if is_postgres_tenant_db():
                tenant_results[default_tenant.id] = migrate_tenant_db(
                    None,
                    tenant_id=default_tenant.id,
                )
            else:
                tenant_results[default_tenant.id] = migrate_tenant_db(
                    tenant_db_path(default_tenant.id),
                    tenant_id=default_tenant.id,
                )
        if not is_postgres_tenant_db():
            _import_legacy_database_if_needed(default_tenant.id)

    return {
        "control": control_result,
        "tenants": tenant_results,
    }


def _resolve_active_tenant(tenant_id: str | None = None):
    raw_tenant_id = (
        tenant_id if tenant_id is not None else require_current_tenant().tenant_id
    )
    validated_id = validate_tenant_id(raw_tenant_id)

    tenant = get_tenant_by_id(validated_id)
    if tenant is None:
        raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

    if tenant.status not in USABLE_TENANT_STATUSES:
        raise TenantStatusError(
            f"Tenant '{tenant.id}' is not accessible (status={tenant.status})"
        )

    return tenant


def _resolve_active_tenant_db_path(tenant_id: str | None = None):
    tenant = _resolve_active_tenant(tenant_id)
    db_path = tenant_db_path(tenant.id)
    if not db_path.exists():
        raise TenantNotFoundError(
            f"Database file does not exist for tenant '{tenant.id}'"
        )
    return db_path


@contextmanager
def get_session(tenant_id: str | None = None) -> Generator[Any, None, None]:
    """Open a transactional connection for the active (or specified) tenant.

    Refuses to open any database when tenant context is missing, unknown,
    suspended, deleted, or missing its provisioned SQLite database file.
    """
    if is_postgres_tenant_db():
        tenant = _resolve_active_tenant(tenant_id)
        schema = postgres_tenant_schema(tenant.id)
        quoted_schema = quote_pg_identifier(schema)
        conn = open_postgres_connection(postgres_tenant_database_url())
        try:
            conn.execute_raw(f"SET LOCAL search_path TO {quoted_schema}")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    db_path = _resolve_active_tenant_db_path(tenant_id)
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
