"""Platform admin tenant lifecycle management and tenant-scoped data export."""

from __future__ import annotations

import sqlite3
from typing import Any

from auth.audit import record_audit_event
from auth.sessions import format_utc, utc_now
from db.control import (
    get_control_session,
    is_postgres_tenant_db,
    postgres_tenant_database_url,
)
from db.postgres import (
    open_postgres_connection,
    postgres_tenant_schema,
    quote_pg_identifier,
)
from tenants.errors import TenantNotFoundError
from tenants.service import (
    TenantRecord,
    delete_tenant,
    get_tenant_by_id,
    list_tenants,
    tenant_db_path,
    update_tenant_status,
)
from tenants.slugs import validate_tenant_id


def _serialize_tenant(record: TenantRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "slug": record.slug,
        "display_name": record.display_name,
        "status": record.status,
        "custom_domain": record.custom_domain,
        "custom_domain_verified": record.custom_domain_verified,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "deleted_at": record.deleted_at,
    }


def list_all_tenants(*, include_deleted: bool = True) -> list[dict[str, Any]]:
    """Return all tenants from the control database without secrets or credentials."""
    return [_serialize_tenant(record) for record in list_tenants(include_deleted=include_deleted)]


def suspend_tenant(
    tenant_id: str,
    *,
    admin_id: str,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Suspend a tenant, revoke all active tenant sessions, and record an audit event."""
    validated_id = validate_tenant_id(tenant_id)
    updated = update_tenant_status(validated_id, "suspended")

    now_str = format_utc(utc_now())
    with get_control_session(immediate=True) as conn:
        cursor = conn.execute(
            """UPDATE sessions
               SET revoked_at = ?
               WHERE tenant_id = ? AND revoked_at IS NULL""",
            (now_str, updated.id),
        )
        revoked_sessions = int(cursor.rowcount)
        record_audit_event(
            action="admin.tenant_suspended",
            actor_type="platform_admin",
            actor_id=admin_id,
            tenant_id=updated.id,
            target_type="tenant",
            target_id=updated.id,
            detail={
                "slug": updated.slug,
                "revoked_sessions": revoked_sessions,
            },
            ip_address=ip_address,
            conn=conn,
        )

    return {
        "tenant": _serialize_tenant(updated),
        "revoked_sessions": revoked_sessions,
    }


def activate_tenant(
    tenant_id: str,
    *,
    admin_id: str,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Activate a pending or suspended tenant and record an audit event."""
    validated_id = validate_tenant_id(tenant_id)
    updated = update_tenant_status(validated_id, "active")

    with get_control_session(immediate=True) as conn:
        record_audit_event(
            action="admin.tenant_activated",
            actor_type="platform_admin",
            actor_id=admin_id,
            tenant_id=updated.id,
            target_type="tenant",
            target_id=updated.id,
            detail={"slug": updated.slug},
            ip_address=ip_address,
            conn=conn,
        )

    return {"tenant": _serialize_tenant(updated)}


def export_tenant_data(
    tenant_id: str,
    *,
    admin_id: str,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Export only the target tenant's control record and tenant SQLite tables.

    Never reads secrets, user password hashes, sessions, or any other tenant's database.
    """
    validated_id = validate_tenant_id(tenant_id)
    tenant = get_tenant_by_id(validated_id)
    if tenant is None:
        raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

    incidents: list[dict[str, Any]] = []
    ticket_reviews: list[dict[str, Any]] = []
    review_actions: list[dict[str, Any]] = []

    if is_postgres_tenant_db():
        schema = postgres_tenant_schema(tenant.id)
        quoted_schema = quote_pg_identifier(schema)
        pg_conn = open_postgres_connection(postgres_tenant_database_url())
        try:
            schema_row = pg_conn.execute(
                "SELECT 1 FROM information_schema.schemata WHERE schema_name = ?",
                (schema,),
            ).fetchone()
            database_present = schema_row is not None
            if database_present:
                pg_conn.execute_raw(f"SET LOCAL search_path TO {quoted_schema}")
                tables = {
                    row[0]
                    for row in pg_conn.execute_raw(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = current_schema()"
                    ).fetchall()
                }
                if "incidents" in tables:
                    incidents = [
                        dict(row)
                        for row in pg_conn.execute(
                            "SELECT * FROM incidents ORDER BY id ASC"
                        ).fetchall()
                    ]
                if "ticket_reviews" in tables:
                    ticket_reviews = [
                        dict(row)
                        for row in pg_conn.execute(
                            "SELECT * FROM ticket_reviews ORDER BY received_at ASC, ticket_id ASC"
                        ).fetchall()
                    ]
                if "review_actions" in tables:
                    review_actions = [
                        dict(row)
                        for row in pg_conn.execute(
                            "SELECT * FROM review_actions ORDER BY created_at ASC, request_id ASC"
                        ).fetchall()
                    ]
            pg_conn.rollback()
        finally:
            pg_conn.close()
    else:
        db_path = tenant_db_path(tenant.id)
        database_present = db_path.exists()

        if database_present:
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=5,
            )
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "incidents" in tables:
                    incidents = [
                        dict(row)
                        for row in conn.execute(
                            "SELECT * FROM incidents ORDER BY id ASC"
                        ).fetchall()
                    ]
                if "ticket_reviews" in tables:
                    ticket_reviews = [
                        dict(row)
                        for row in conn.execute(
                            "SELECT * FROM ticket_reviews ORDER BY received_at ASC, ticket_id ASC"
                        ).fetchall()
                    ]
                if "review_actions" in tables:
                    review_actions = [
                        dict(row)
                        for row in conn.execute(
                            "SELECT * FROM review_actions ORDER BY created_at ASC, request_id ASC"
                        ).fetchall()
                    ]
            finally:
                conn.close()

    with get_control_session(immediate=True) as conn:
        record_audit_event(
            action="admin.tenant_exported",
            actor_type="platform_admin",
            actor_id=admin_id,
            tenant_id=tenant.id,
            target_type="tenant",
            target_id=tenant.id,
            detail={
                "slug": tenant.slug,
                "database_present": database_present,
                "incident_count": len(incidents),
                "review_count": len(ticket_reviews),
                "action_count": len(review_actions),
            },
            ip_address=ip_address,
            conn=conn,
        )

    tenant_payload = _serialize_tenant(tenant)
    tenant_payload["settings"] = dict(tenant.settings)

    return {
        "exported_at": format_utc(utc_now()),
        "tenant": tenant_payload,
        "incidents": incidents,
        "ticket_reviews": ticket_reviews,
        "review_actions": review_actions,
    }


def delete_tenant_as_admin(
    tenant_id: str,
    *,
    admin_id: str,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Archive-delete the tenant, revoke all tenant sessions, and record an audit event."""
    validated_id = validate_tenant_id(tenant_id)
    tenant = get_tenant_by_id(validated_id)
    if tenant is None:
        raise TenantNotFoundError(f"Unknown tenant: {validated_id}")

    deletion = delete_tenant(tenant.id, archive=True)

    now_str = format_utc(utc_now())
    with get_control_session(immediate=True) as conn:
        cursor = conn.execute(
            """UPDATE sessions
               SET revoked_at = ?
               WHERE tenant_id = ? AND revoked_at IS NULL""",
            (now_str, tenant.id),
        )
        revoked_sessions = int(cursor.rowcount)
        record_audit_event(
            action="admin.tenant_deleted",
            actor_type="platform_admin",
            actor_id=admin_id,
            tenant_id=tenant.id,
            target_type="tenant",
            target_id=tenant.id,
            detail={
                "slug": tenant.slug,
                "archived": deletion["archived"],
                "data_removed": deletion["data_removed"],
                "revoked_sessions": revoked_sessions,
            },
            ip_address=ip_address,
            conn=conn,
        )

    return {
        "tenant_id": tenant.id,
        "slug": tenant.slug,
        "status": "deleted",
        "archived": deletion["archived"],
        "data_removed": deletion["data_removed"],
        "revoked_sessions": revoked_sessions,
    }
