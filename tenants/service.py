"""Tenant provisioning, lookup, lifecycle status, and deletion service."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import settings
from db.control import (
    control_db_exists,
    get_control_session,
    init_control_db,
    is_postgres_control_db,
    is_postgres_tenant_db,
    postgres_tenant_database_url,
)
from db.migrations import MigrationResult, migrate_tenant_db
from db.postgres import (
    normalize_postgres_url,
    open_postgres_connection,
    postgres_archived_tenant_schema,
    postgres_tenant_schema,
    quote_pg_identifier,
)
from security.hosts import normalize_host
from tenants.errors import (
    TenantError,
    TenantNotFoundError,
    TenantStatusError,
)
from tenants.slugs import RESERVED_SLUGS, validate_slug, validate_tenant_id

logger = logging.getLogger("nexus.tenants")

VALID_TENANT_STATUSES: frozenset[str] = frozenset(
    {"pending", "active", "suspended", "deleted"}
)
USABLE_TENANT_STATUSES: frozenset[str] = frozenset({"pending", "active"})


@dataclass(frozen=True)
class TenantRecord:
    """Control-database tenant record."""

    id: str
    slug: str
    display_name: str
    status: str
    custom_domain: str | None
    custom_domain_verified: bool
    settings: dict[str, Any]
    created_at: str
    updated_at: str
    deleted_at: str | None


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row_to_record(row: sqlite3.Row) -> TenantRecord:
    raw_settings = row["settings_json"] or "{}"
    try:
        parsed_settings = json.loads(raw_settings)
        if not isinstance(parsed_settings, dict):
            parsed_settings = {}
    except json.JSONDecodeError:
        parsed_settings = {}

    return TenantRecord(
        id=row["id"],
        slug=row["slug"],
        display_name=row["display_name"],
        status=row["status"],
        custom_domain=row["custom_domain"],
        custom_domain_verified=bool(row["custom_domain_verified"]),
        settings=parsed_settings,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
    )


def tenants_data_dir() -> Path:
    """Return the root directory storing per-tenant SQLite subdirectories."""
    return Path(settings.TENANTS_DATA_DIR)


def tenant_dir_path(tenant_id: str) -> Path:
    """Return the isolated directory for a validated tenant_id."""
    validated_id = validate_tenant_id(tenant_id)
    base_dir = tenants_data_dir().resolve()
    candidate = (base_dir / validated_id).resolve()
    if not candidate.is_relative_to(base_dir) or candidate == base_dir:
        raise TenantNotFoundError("Invalid tenant storage path")
    return candidate


def tenant_db_path(tenant_id: str) -> Path:
    """Return the SQLite database file path `{TENANTS_DATA_DIR}/{tenant_id}/nexus.db`."""
    return tenant_dir_path(tenant_id) / "nexus.db"


def get_tenant_by_id(tenant_id: str) -> TenantRecord | None:
    """Look up a tenant by ID from the control database."""
    try:
        validated_id = validate_tenant_id(tenant_id)
    except TenantNotFoundError:
        return None

    if not control_db_exists():
        return None

    with get_control_session() as conn:
        row = conn.execute(
            "SELECT * FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
    return _row_to_record(row) if row is not None else None


def get_tenant_by_slug(slug: str) -> TenantRecord | None:
    """Look up a tenant by slug from the control database."""
    if not slug or not control_db_exists():
        return None

    with get_control_session() as conn:
        row = conn.execute(
            "SELECT * FROM tenants WHERE slug = ?",
            (slug.strip().lower(),),
        ).fetchone()
    return _row_to_record(row) if row is not None else None


def get_tenant_by_custom_domain(
    domain: str,
    *,
    verified_only: bool = True,
) -> TenantRecord | None:
    """Look up a tenant by normalized custom domain."""
    normalized = normalize_host(domain)
    if not normalized or not control_db_exists():
        return None

    query = "SELECT * FROM tenants WHERE custom_domain = ?"
    if verified_only:
        query += " AND custom_domain_verified = 1"

    with get_control_session() as conn:
        row = conn.execute(query, (normalized,)).fetchone()
    return _row_to_record(row) if row is not None else None


def list_tenants(*, include_deleted: bool = False) -> list[TenantRecord]:
    """List tenants registered in the control database."""
    if not control_db_exists():
        return []

    query = "SELECT * FROM tenants"
    if not include_deleted:
        query += " WHERE status != 'deleted'"
    query += " ORDER BY created_at ASC, id ASC"

    with get_control_session() as conn:
        rows = conn.execute(query).fetchall()
    return [_row_to_record(row) for row in rows]


def resolve_tenant_for_host(raw_host: str | None) -> TenantRecord | None:
    """Resolve a tenant from an HTTP Host header via subdomain or verified custom domain."""
    host = normalize_host(raw_host)
    if not host or not control_db_exists():
        return None

    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    if base_domain:
        if host == base_domain:
            return None
        suffix = f".{base_domain}"
        if host.endswith(suffix):
            subdomain = host[: -len(suffix)]
            if not subdomain or "." in subdomain or subdomain in RESERVED_SLUGS:
                return None
            return get_tenant_by_slug(subdomain)

    return get_tenant_by_custom_domain(host, verified_only=True)


def create_tenant(
    slug: str,
    display_name: str,
    *,
    tenant_id: str | None = None,
    status: str = "active",
    custom_domain: str | None = None,
    custom_domain_verified: bool = False,
    settings_dict: dict[str, Any] | None = None,
) -> tuple[TenantRecord, MigrationResult]:
    """Idempotently provision a tenant in the control DB and initialize its SQLite DB."""
    validated_slug = validate_slug(slug)

    if status not in VALID_TENANT_STATUSES or status == "deleted":
        raise TenantStatusError(f"Invalid initial tenant status: {status!r}")

    clean_display_name = (display_name or "").strip()
    if not clean_display_name:
        raise ValueError("Tenant display_name must not be empty")

    explicit_id = validate_tenant_id(tenant_id) if tenant_id is not None else None
    normalized_domain = normalize_host(custom_domain) if custom_domain else None
    serialized_settings = json.dumps(settings_dict or {}, sort_keys=True)

    with get_control_session(immediate=True) as conn:
        existing_row = conn.execute(
            "SELECT * FROM tenants WHERE slug = ?",
            (validated_slug,),
        ).fetchone()

        created_new = False
        if existing_row is not None:
            existing = _row_to_record(existing_row)
            if existing.status == "deleted":
                raise TenantStatusError(
                    f"Tenant slug '{validated_slug}' has been deleted"
                )
            if explicit_id is not None and explicit_id != existing.id:
                raise TenantError(
                    f"Tenant slug '{validated_slug}' already exists with a different ID"
                )
            record = existing
        else:
            new_id = explicit_id or f"ten_{uuid.uuid4().hex[:16]}"
            id_conflict = conn.execute(
                "SELECT slug FROM tenants WHERE id = ?",
                (new_id,),
            ).fetchone()
            if id_conflict is not None:
                raise TenantError(
                    f"Tenant ID '{new_id}' already belongs to another tenant"
                )

            now = _utc_now()
            # Insert as pending first so a crash before DB initialization never
            # leaves an active tenant row without a provisioned SQLite file.
            conn.execute(
                """INSERT INTO tenants
                   (id, slug, display_name, status, custom_domain,
                    custom_domain_verified, settings_json, created_at, updated_at)
                   VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)""",
                (
                    new_id,
                    validated_slug,
                    clean_display_name,
                    normalized_domain,
                    1 if (normalized_domain and custom_domain_verified) else 0,
                    serialized_settings,
                    now,
                    now,
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM tenants WHERE id = ?",
                (new_id,),
            ).fetchone()
            record = _row_to_record(inserted)
            created_new = True

    if is_postgres_tenant_db():
        # run_postgres_migrations executes CREATE SCHEMA and DDL inside a single
        # advisory-locked transaction, so PostgreSQL rolls back atomically on
        # failure without needing an unlocked compensating DROP SCHEMA.
        migration_result = migrate_tenant_db(None, tenant_id=record.id)
    else:
        db_path = tenant_db_path(record.id)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        migration_result = migrate_tenant_db(db_path, tenant_id=record.id)

    if status != "pending" and (created_new or record.status == "pending"):
        now = _utc_now()
        with get_control_session(immediate=True) as conn:
            conn.execute(
                """UPDATE tenants
                   SET status = ?, updated_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, now, record.id),
            )
            refreshed = conn.execute(
                "SELECT * FROM tenants WHERE id = ?",
                (record.id,),
            ).fetchone()
            if refreshed is not None:
                record = _row_to_record(refreshed)

    logger.info(
        "tenant_provisioned tenant_id=%s slug=%s status=%s schema_version=%s",
        record.id,
        record.slug,
        record.status,
        migration_result.current_version or "none",
    )
    return record, migration_result


def update_tenant_status(tenant_id: str, status: str) -> TenantRecord:
    """Transition a tenant's lifecycle status in the control database."""
    validated_id = validate_tenant_id(tenant_id)
    if status not in VALID_TENANT_STATUSES:
        raise TenantStatusError(f"Unsupported tenant status: {status!r}")

    now = _utc_now()
    with get_control_session(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
        if row is None:
            raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

        if row["status"] == "deleted" and status != "deleted":
            raise TenantStatusError("Deleted tenants cannot be reactivated")

        deleted_at = row["deleted_at"] or (now if status == "deleted" else None)
        if status == "deleted":
            conn.execute(
                """UPDATE tenants
                   SET status = 'deleted', updated_at = ?, deleted_at = COALESCE(deleted_at, ?)
                   WHERE id = ?""",
                (now, deleted_at, validated_id),
            )
        else:
            cursor = conn.execute(
                """UPDATE tenants
                   SET status = ?, updated_at = ?, deleted_at = NULL
                   WHERE id = ? AND status != 'deleted'""",
                (status, now, validated_id),
            )
            if cursor.rowcount == 0:
                raise TenantStatusError("Deleted tenants cannot be reactivated")
        updated = conn.execute(
            "SELECT * FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
    return _row_to_record(updated)


def set_custom_domain(
    tenant_id: str,
    domain: str | None,
    *,
    verified: bool = False,
) -> TenantRecord:
    """Associate or clear a tenant's custom domain and verification state."""
    validated_id = validate_tenant_id(tenant_id)
    normalized = normalize_host(domain) if domain else None
    now = _utc_now()
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT 1 FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
        if row is None:
            raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

        conn.execute(
            """UPDATE tenants
               SET custom_domain = ?, custom_domain_verified = ?, updated_at = ?
               WHERE id = ?""",
            (
                normalized,
                1 if (normalized and verified) else 0,
                now,
                validated_id,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
    return _row_to_record(updated)


def _apply_postgres_schema_deletion(
    pg_conn: Any,
    schema: str,
    *,
    archive: bool,
) -> tuple[bool, str | None]:
    """Archive (rename) or permanently drop a tenant PostgreSQL schema."""
    existed = (
        pg_conn.execute(
            "SELECT 1 FROM information_schema.schemata WHERE schema_name = ?",
            (schema,),
        ).fetchone()
        is not None
    )
    if not existed:
        return False, None

    quoted_schema = quote_pg_identifier(schema)
    if archive:
        archived_schema = postgres_archived_tenant_schema(schema)
        quoted_archived = quote_pg_identifier(archived_schema)
        pg_conn.execute_raw(
            f"ALTER SCHEMA {quoted_schema} RENAME TO {quoted_archived}"
        )
        return True, archived_schema

    pg_conn.execute_raw(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
    return True, None


def delete_tenant(tenant_id: str, *, archive: bool = True) -> dict[str, Any]:
    """Mark a tenant deleted in control DB and archive or remove only its storage."""
    validated_id = validate_tenant_id(tenant_id)
    now = _utc_now()

    if is_postgres_tenant_db():
        schema = postgres_tenant_schema(validated_id)
        tenant_pg_url = postgres_tenant_database_url()
        same_postgres_store = (
            is_postgres_control_db()
            and normalize_postgres_url(settings.CONTROL_DATABASE_URL)
            == normalize_postgres_url(tenant_pg_url)
        )

        if same_postgres_store:
            with get_control_session(immediate=True) as conn:
                row = conn.execute(
                    "SELECT * FROM tenants WHERE id = ?",
                    (validated_id,),
                ).fetchone()
                if row is None:
                    raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

                deleted_at = row["deleted_at"] or now
                conn.execute(
                    """UPDATE tenants
                       SET status = 'deleted', updated_at = ?, deleted_at = ?
                       WHERE id = ?""",
                    (now, deleted_at, validated_id),
                )
                removed, archived_schema = _apply_postgres_schema_deletion(
                    conn,
                    schema,
                    archive=archive,
                )
        else:
            existing_tenant = get_tenant_by_id(validated_id)
            if existing_tenant is None:
                raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

            pg_conn = open_postgres_connection(tenant_pg_url)
            try:
                removed, archived_schema = _apply_postgres_schema_deletion(
                    pg_conn,
                    schema,
                    archive=archive,
                )
                pg_conn.commit()
            except Exception:
                pg_conn.rollback()
                raise
            finally:
                pg_conn.close()

            with get_control_session(immediate=True) as conn:
                row = conn.execute(
                    "SELECT * FROM tenants WHERE id = ?",
                    (validated_id,),
                ).fetchone()
                if row is None:
                    raise TenantNotFoundError(f"Unknown tenant: {validated_id}")
                deleted_at = row["deleted_at"] or now
                conn.execute(
                    """UPDATE tenants
                       SET status = 'deleted', updated_at = ?, deleted_at = ?
                       WHERE id = ?""",
                    (now, deleted_at, validated_id),
                )

        logger.info(
            "tenant_deleted tenant_id=%s archived=%s data_removed=%s",
            validated_id,
            bool(archived_schema),
            removed,
        )
        return {
            "tenant_id": validated_id,
            "status": "deleted",
            "archived": bool(archived_schema),
            "archived_path": archived_schema,
            "data_removed": removed,
        }

    with get_control_session() as conn:
        row = conn.execute(
            "SELECT * FROM tenants WHERE id = ?",
            (validated_id,),
        ).fetchone()
        if row is None:
            raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

        deleted_at = row["deleted_at"] or now
        conn.execute(
            """UPDATE tenants
               SET status = 'deleted', updated_at = ?, deleted_at = ?
               WHERE id = ?""",
            (now, deleted_at, validated_id),
        )

    tenant_dir = tenant_dir_path(validated_id)
    archived_path: Path | None = None
    removed = False

    if tenant_dir.exists():
        if archive:
            archive_root = tenants_data_dir().resolve() / "_archived"
            archive_root.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            archived_path = archive_root / f"{validated_id}-{stamp}-{uuid.uuid4().hex[:8]}"
            shutil.move(str(tenant_dir), str(archived_path))
        else:
            shutil.rmtree(tenant_dir)
        removed = True

    logger.info(
        "tenant_deleted tenant_id=%s archived=%s data_removed=%s",
        validated_id,
        bool(archived_path),
        removed,
    )
    return {
        "tenant_id": validated_id,
        "status": "deleted",
        "archived": bool(archived_path),
        "archived_path": str(archived_path) if archived_path else None,
        "data_removed": removed,
    }


def ensure_default_tenant() -> TenantRecord:
    """Ensure the control DB and default local workspace tenant exist."""
    init_control_db()
    record, _ = create_tenant(
        slug=settings.DEFAULT_TENANT_SLUG,
        display_name="Default Workspace",
        status="active",
    )
    return record
