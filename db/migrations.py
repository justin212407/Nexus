"""Ordered, idempotent SQL migration runner for SQLite and PostgreSQL DBs."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from config import settings
from db.control import (
    control_database_path,
    is_postgres_control_db,
    is_postgres_tenant_db,
    postgres_tenant_database_url,
)
from db.postgres import (
    CONTROL_ADVISORY_LOCK_KEY,
    open_postgres_connection,
    postgres_tenant_schema,
    quote_pg_identifier,
)

logger = logging.getLogger("nexus.migrations")

MIGRATIONS_ROOT = Path(__file__).resolve().parents[1] / "migrations"
CONTROL_MIGRATIONS_DIR = MIGRATIONS_ROOT / "control"
TENANT_MIGRATIONS_DIR = MIGRATIONS_ROOT / "tenant"
POSTGRES_CONTROL_MIGRATIONS_DIR = MIGRATIONS_ROOT / "postgres" / "control"
POSTGRES_TENANT_MIGRATIONS_DIR = MIGRATIONS_ROOT / "postgres" / "tenant"

_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
)
"""

_CREATE_PG_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
)
"""


@dataclass(frozen=True)
class MigrationResult:
    """Summary of a migration run."""

    target: str
    applied: tuple[str, ...]
    current_version: str | None
    total_versions: tuple[str, ...]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["applied"] = list(self.applied)
        data["total_versions"] = list(self.total_versions)
        return data


def _split_sql_statements(sql: str) -> Iterator[str]:
    """Yield individual complete SQL statements, including multiple statements per line.

    Tracks SQL string literals, quoted identifiers, and line/block comments,
    using ``sqlite3.complete_statement`` on semicolons so compound statements
    such as triggers (``BEGIN ... END;``) are not split prematurely.
    """
    buf: list[str] = []
    i = 0
    length = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < length:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < length else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append(ch)
            buf.append(nxt)
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            buf.append(ch)
            buf.append(nxt)
            in_block_comment = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue

        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            if sqlite3.complete_statement(candidate):
                statement = candidate.strip()
                if statement and not _is_comment_only(statement):
                    yield statement
                buf = []
        i += 1

    remainder = "".join(buf).strip()
    if remainder and not _is_comment_only(remainder):
        yield remainder


def _is_comment_only(statement: str) -> bool:
    for line in statement.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


def _discover_migrations(migrations_dir: Path) -> list[tuple[str, Path]]:
    if not migrations_dir.is_dir():
        raise FileNotFoundError(f"Migrations directory not found: {migrations_dir}")
    files = sorted(migrations_dir.glob("*.sql"), key=lambda path: path.name)
    return [(path.stem, path) for path in files]


def run_migrations(
    db_path: Path,
    migrations_dir: Path,
    *,
    target: str,
) -> MigrationResult:
    """Apply all pending ordered .sql migrations to a SQLite database."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    discovered = _discover_migrations(migrations_dir)

    conn = sqlite3.connect(db_path, isolation_level=None)
    applied_now: list[str] = []
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        for version, sql_path in discovered:
            sql_text = sql_path.read_text(encoding="utf-8")
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?",
                    (version,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    continue

                for statement in _split_sql_statements(sql_text):
                    conn.execute(statement)

                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, now),
                )
                conn.execute("COMMIT")
                applied_now.append(version)
            except Exception:
                conn.execute("ROLLBACK")
                raise

        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        all_versions = tuple(row[0] for row in rows)
    finally:
        conn.close()

    current_version = all_versions[-1] if all_versions else None
    result = MigrationResult(
        target=target,
        applied=tuple(applied_now),
        current_version=current_version,
        total_versions=all_versions,
    )
    logger.info(
        "migrations_checked target=%s applied=%s current_version=%s",
        target,
        ",".join(applied_now) if applied_now else "none",
        current_version or "none",
    )
    return result


def run_postgres_migrations(
    db_url: str,
    migrations_dir: Path,
    *,
    schema: str,
    target: str,
) -> MigrationResult:
    """Apply all pending ordered .sql migrations into a PostgreSQL schema."""
    quoted_schema = quote_pg_identifier(schema)
    discovered = _discover_migrations(migrations_dir)

    conn = open_postgres_connection(db_url)
    applied_now: list[str] = []
    try:
        conn.execute_raw(f"SELECT pg_advisory_xact_lock({CONTROL_ADVISORY_LOCK_KEY})")
        if schema != "public":
            conn.execute_raw(f"CREATE SCHEMA IF NOT EXISTS {quoted_schema}")
        conn.execute_raw(f"SET LOCAL search_path TO {quoted_schema}")
        conn.execute_raw(_CREATE_PG_SCHEMA_MIGRATIONS_SQL)

        for version, sql_path in discovered:
            existing = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (version,),
            ).fetchone()
            if existing is not None:
                continue

            sql_text = sql_path.read_text(encoding="utf-8")
            for statement in _split_sql_statements(sql_text):
                conn.execute_raw(statement)

            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, now),
            )
            applied_now.append(version)

        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        all_versions = tuple(row[0] for row in rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    current_version = all_versions[-1] if all_versions else None
    result = MigrationResult(
        target=target,
        applied=tuple(applied_now),
        current_version=current_version,
        total_versions=all_versions,
    )
    logger.info(
        "migrations_checked target=%s applied=%s current_version=%s",
        target,
        ",".join(applied_now) if applied_now else "none",
        current_version or "none",
    )
    return result


def get_applied_migrations(db_path: Path) -> list[str]:
    """Return ordered list of applied migration versions for a SQLite database."""
    if not db_path.exists():
        return []
    conn = sqlite3.connect(db_path)
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        if table is None:
            return []
        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        return [row[0] for row in rows]
    finally:
        conn.close()


def migrate_control_db(db_path: Path | None = None) -> MigrationResult:
    """Run all ordered migrations against the control database."""
    if db_path is None and is_postgres_control_db():
        return run_postgres_migrations(
            settings.CONTROL_DATABASE_URL,
            POSTGRES_CONTROL_MIGRATIONS_DIR,
            schema="public",
            target="control",
        )
    resolved = control_database_path() if db_path is None else Path(db_path)
    return run_migrations(resolved, CONTROL_MIGRATIONS_DIR, target="control")


def migrate_tenant_db(
    db_path: Path | None = None,
    *,
    tenant_id: str | None = None,
) -> MigrationResult:
    """Run all ordered migrations against a single tenant DB (Postgres schema or SQLite file)."""
    target = f"tenant:{tenant_id}" if tenant_id else "tenant"
    if is_postgres_tenant_db():
        if not tenant_id:
            raise ValueError(
                "tenant_id is required when migrating a PostgreSQL tenant schema"
            )
        schema = postgres_tenant_schema(tenant_id)
        return run_postgres_migrations(
            postgres_tenant_database_url(),
            POSTGRES_TENANT_MIGRATIONS_DIR,
            schema=schema,
            target=target,
        )
    if db_path is None:
        raise ValueError("db_path is required when migrating a SQLite tenant database")
    return run_migrations(Path(db_path), TENANT_MIGRATIONS_DIR, target=target)


def migrate_all_tenants() -> dict[str, MigrationResult]:
    """Run tenant migrations for all non-deleted tenants registered in control DB."""
    from tenants.service import list_tenants, tenant_db_path

    results: dict[str, MigrationResult] = {}
    postgres_mode = is_postgres_tenant_db()
    for tenant in list_tenants(include_deleted=False):
        if postgres_mode:
            results[tenant.id] = migrate_tenant_db(None, tenant_id=tenant.id)
        else:
            db_path = tenant_db_path(tenant.id)
            if db_path.exists() or tenant.status == "pending":
                results[tenant.id] = migrate_tenant_db(db_path, tenant_id=tenant.id)
    return results


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running control and tenant database migrations."""
    parser = argparse.ArgumentParser(
        description="Run ordered migrations for NEXUS control and tenant databases."
    )
    parser.add_argument(
        "--control-only",
        action="store_true",
        help="Run only control database migrations.",
    )
    parser.add_argument(
        "--tenant",
        dest="tenant_id",
        default=None,
        help="Run migrations for a specific tenant ID after migrating control DB.",
    )
    args = parser.parse_args(argv)

    control_result = migrate_control_db()
    report: dict[str, object] = {"control": control_result.to_dict(), "tenants": {}}

    if not args.control_only:
        if args.tenant_id:
            from tenants.errors import TenantNotFoundError, TenantStatusError
            from tenants.service import get_tenant_by_id, tenant_db_path

            tenant = get_tenant_by_id(args.tenant_id)
            if tenant is None:
                raise TenantNotFoundError(f"Unknown tenant: {args.tenant_id}")
            if tenant.status == "deleted":
                raise TenantStatusError(
                    f"Cannot migrate deleted tenant: {tenant.id}"
                )
            if is_postgres_tenant_db():
                result = migrate_tenant_db(None, tenant_id=tenant.id)
            else:
                db_path = tenant_db_path(tenant.id)
                if tenant.status != "pending" and not db_path.exists():
                    raise TenantNotFoundError(
                        f"Database file does not exist for tenant '{tenant.id}'"
                    )
                result = migrate_tenant_db(db_path, tenant_id=tenant.id)
            report["tenants"] = {tenant.id: result.to_dict()}
        else:
            tenant_results = migrate_all_tenants()
            report["tenants"] = {
                tenant_id: result.to_dict()
                for tenant_id, result in tenant_results.items()
            }

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
