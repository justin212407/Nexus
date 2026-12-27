"""Comprehensive tests for dual-backend PostgreSQL + SQLite storage (Issue #60)."""

from __future__ import annotations

import datetime
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import psycopg
import pytest

from admin.auth import create_platform_admin
from admin.service import export_tenant_data
from config import settings
from db import migrations as mig_mod
from db import postgres as pg_mod
from db.control import (
    control_db_exists,
    get_control_session,
    is_postgres_control_db,
    is_postgres_tenant_db,
)
from db.migrations import migrate_control_db, migrate_tenant_db
from db.ops import (
    get_avg_confidence,
    get_brief_by_ticket_id,
    get_recent_briefs,
    get_stats,
    save_brief,
    ticket_exists,
)
from db.postgres import (
    CONTROL_ADVISORY_LOCK_KEY,
    HybridRow,
    is_postgres_url,
    normalize_postgres_url,
    postgres_archived_tenant_schema,
    postgres_tenant_schema,
    quote_pg_identifier,
    translate_sql_for_postgres,
)
from db.session import get_session, init_db
from integrations.outbound import (
    list_outbound_deliveries,
    reserve_outbound_delivery,
)
from jobs.queue import claim_next_job, complete_job, enqueue_job
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from scripts.migrate_sqlite_to_postgres import (
    migrate_tenant_sqlite_to_postgres,
)
from security import health as readiness
from tenants.context import tenant_context
from tenants.errors import TenantNotFoundError, TenantStatusError
from tenants.secrets import (
    delete_tenant_secret,
    get_tenant_provider_settings,
    get_tenant_secret,
    list_tenant_secrets,
    save_tenant_secret,
    update_tenant_provider_settings,
)
from tenants.service import (
    create_tenant,
    delete_tenant,
    get_tenant_by_id,
    get_tenant_by_slug,
    tenant_db_path,
    update_tenant_status,
)


# ---------------------------------------------------------------------------
# Postgres-simulating DB-API harness (isolated SQLite database per schema)
# ---------------------------------------------------------------------------

_CREATE_SCHEMA_RE = re.compile(
    r'\ACREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\s+"([a-z][a-z0-9_]{0,62})"\s*;?\Z',
    re.IGNORECASE,
)
_DROP_SCHEMA_RE = re.compile(
    r'\ADROP\s+SCHEMA\s+IF\s+EXISTS\s+"([a-z][a-z0-9_]{0,62})"\s+CASCADE\s*;?\Z',
    re.IGNORECASE,
)
_ALTER_SCHEMA_RENAME_RE = re.compile(
    r'\AALTER\s+SCHEMA\s+"([a-z][a-z0-9_]{0,62})"\s+RENAME\s+TO\s+"([a-z][a-z0-9_]{0,62})"\s*;?\Z',
    re.IGNORECASE,
)
_SET_SEARCH_PATH_RE = re.compile(
    r'\ASET\s+LOCAL\s+search_path\s+TO\s+"?([a-z][a-z0-9_]{0,62})"?\s*;?\Z',
    re.IGNORECASE,
)
_SET_STATEMENT_TIMEOUT_RE = re.compile(
    r"\ASET\s+LOCAL\s+statement_timeout\s*=\s*'([^']+)'\s*;?\Z",
    re.IGNORECASE,
)
_ADVISORY_LOCK_RE = re.compile(
    r"\ASELECT\s+pg_advisory_xact_lock\(\s*(\d+)\s*\)\s*;?\Z",
    re.IGNORECASE,
)
_SETVAL_RE = re.compile(
    r"\ASELECT\s+setval\s*\(",
    re.IGNORECASE,
)
_INFO_SCHEMA_TABLES_RE = re.compile(
    r"\ASELECT\s+table_name\s+FROM\s+information_schema\.tables\s+WHERE\s+table_schema\s*=\s*current_schema\(\)\s*;?\Z",
    re.IGNORECASE,
)
_INFO_SCHEMA_SCHEMATA_RE = re.compile(
    r"\ASELECT\s+1\s+FROM\s+information_schema\.schemata\s+WHERE\s+schema_name\s*=\s*%s\s*;?\Z",
    re.IGNORECASE,
)


def _assert_no_untranslated_qmark(sql: str) -> None:
    """Assert that SQL sent to Postgres contains no raw `?` outside literals/comments."""
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"' and i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                if sql[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        assert ch != "?", f"Untranslated SQLite placeholder '?' sent to Postgres: {sql!r}"
        i += 1


def _pg_to_sqlite_emulation(sql: str, has_params: bool) -> str:
    """Convert valid PostgreSQL SQL back to SQLite syntax for the in-process fake cluster."""
    _assert_no_untranslated_qmark(sql)

    converted = re.sub(
        r"\bBIGSERIAL\s+PRIMARY\s+KEY\b",
        "INTEGER PRIMARY KEY AUTOINCREMENT",
        sql,
        flags=re.IGNORECASE,
    )
    converted = converted.replace(
        "to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')",
        "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
    )
    converted = converted.replace(
        "to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')",
        "datetime('now')",
    )

    if has_params or "%s" in converted or "%%" in converted:
        out: list[str] = []
        i = 0
        n = len(converted)
        while i < n:
            if converted[i] == "%" and i + 1 < n:
                nxt = converted[i + 1]
                if nxt == "s":
                    out.append("?")
                    i += 2
                    continue
                if nxt == "%":
                    out.append("%")
                    i += 2
                    continue
            out.append(converted[i])
            i += 1
        converted = "".join(out)

    return converted


class _MemoryResultCursor:
    """Minimal DB-API cursor for synthetic Postgres metadata responses."""

    def __init__(self, columns: tuple[str, ...], rows: list[tuple[Any, ...]]) -> None:
        self.description = tuple((c, None, None, None, None, None, None) for c in columns)
        self._rows = list(rows)
        self._index = 0
        self.rowcount = len(rows)

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        remaining = self._rows[self._index :]
        self._index = len(self._rows)
        return remaining

    def fetchmany(self, size: int = 1):
        chunk = self._rows[self._index : self._index + size]
        self._index += len(chunk)
        return chunk

    def close(self) -> None:
        pass


class _FakePostgresCursor:
    """DB-API cursor delegating to a schema-isolated SQLite database."""

    def __init__(self, pg_conn: _FakePostgresConnection) -> None:
        self._pg_conn = pg_conn
        self._delegate: Any = None

    @property
    def description(self):
        return self._delegate.description if self._delegate is not None else None

    @property
    def rowcount(self) -> int:
        return self._delegate.rowcount if self._delegate is not None else -1

    def execute(self, sql: str, params: Any = None) -> None:
        stripped = sql.strip()
        self._pg_conn.cluster.executed_sql.append(stripped)

        m = _ADVISORY_LOCK_RE.match(stripped)
        if m is not None:
            self._pg_conn.cluster.advisory_locks.append(int(m.group(1)))
            self._delegate = _MemoryResultCursor(("pg_advisory_xact_lock",), [(None,)])
            return

        m = _SET_STATEMENT_TIMEOUT_RE.match(stripped)
        if m is not None:
            self._pg_conn.cluster.statement_timeouts.append(m.group(1))
            self._delegate = _MemoryResultCursor((), [])
            return

        if _SETVAL_RE.match(stripped):
            self._delegate = _MemoryResultCursor(("setval",), [(1,)])
            return

        m = _CREATE_SCHEMA_RE.match(stripped)
        if m is not None:
            schema = m.group(1)
            existed = schema in self._pg_conn.cluster.schemas
            self._pg_conn.cluster.ensure_schema(schema)
            self._pg_conn.cluster.created_schemas.append(schema)
            if not existed:
                self._pg_conn.created_schemas_in_tx.append(schema)
            self._delegate = _MemoryResultCursor((), [])
            return

        m = _ALTER_SCHEMA_RENAME_RE.match(stripped)
        if m is not None:
            old_schema, new_schema = m.group(1), m.group(2)
            if self._pg_conn.cluster.fail_next_alter_schema:
                self._pg_conn.cluster.fail_next_alter_schema = False
                raise psycopg.OperationalError("simulated ALTER SCHEMA failure")
            self._pg_conn.rename_schema_in_tx(old_schema, new_schema)
            self._pg_conn.cluster.renamed_schemas.append((old_schema, new_schema))
            self._delegate = _MemoryResultCursor((), [])
            return

        m = _DROP_SCHEMA_RE.match(stripped)
        if m is not None:
            schema = m.group(1)
            if self._pg_conn.cluster.fail_next_drop_schema:
                self._pg_conn.cluster.fail_next_drop_schema = False
                raise psycopg.OperationalError("simulated DROP SCHEMA failure")
            self._pg_conn.drop_schema_in_tx(schema)
            self._pg_conn.cluster.dropped_schemas.append(schema)
            self._delegate = _MemoryResultCursor((), [])
            return

        m = _SET_SEARCH_PATH_RE.match(stripped)
        if m is not None:
            schema = m.group(1)
            self._pg_conn.set_schema(schema)
            self._pg_conn.cluster.search_paths_used.append(schema)
            self._delegate = _MemoryResultCursor((), [])
            return

        if _INFO_SCHEMA_TABLES_RE.match(stripped):
            conn = self._pg_conn.active_sqlite_conn()
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
            self._delegate = _MemoryResultCursor(
                ("table_name",),
                [(r[0],) for r in rows],
            )
            return

        if _INFO_SCHEMA_SCHEMATA_RE.match(stripped):
            assert params is not None and len(params) == 1
            schema_name = str(params[0])
            exists = schema_name in self._pg_conn.cluster.schemas
            self._delegate = _MemoryResultCursor(
                ("?column?",),
                [(1,)] if exists else [],
            )
            return

        sqlite_sql = _pg_to_sqlite_emulation(stripped, has_params=params is not None)
        conn = self._pg_conn.active_sqlite_conn()
        cur = conn.cursor()
        try:
            if params is None:
                cur.execute(sqlite_sql)
            else:
                cur.execute(sqlite_sql, tuple(params))
        except sqlite3.IntegrityError as exc:
            raise psycopg.IntegrityError(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            raise psycopg.OperationalError(str(exc)) from exc
        self._delegate = cur

    def executemany(self, sql: str, seq_of_params: Any) -> None:
        stripped = sql.strip()
        self._pg_conn.cluster.executed_sql.append(stripped)
        sqlite_sql = _pg_to_sqlite_emulation(stripped, has_params=True)
        conn = self._pg_conn.active_sqlite_conn()
        cur = conn.cursor()
        try:
            cur.executemany(sqlite_sql, [tuple(p) for p in seq_of_params])
        except sqlite3.IntegrityError as exc:
            raise psycopg.IntegrityError(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            raise psycopg.OperationalError(str(exc)) from exc
        self._delegate = cur

    def fetchone(self):
        return self._delegate.fetchone()

    def fetchall(self):
        return self._delegate.fetchall()

    def fetchmany(self, size: int | None = None):
        return (
            self._delegate.fetchmany()
            if size is None
            else self._delegate.fetchmany(size)
        )

    def close(self) -> None:
        if self._delegate is not None:
            self._delegate.close()


class _FakePostgresConnection:
    """DB-API connection bound to a FakePostgresCluster with transactional DDL emulation."""

    paramstyle = "pyformat"

    def __init__(self, cluster: FakePostgresCluster, dsn: str) -> None:
        self.cluster = cluster
        self.dsn = dsn
        self._schema = "public"
        self._open_conns: dict[str, sqlite3.Connection] = {}
        self.created_schemas_in_tx: list[str] = []
        self._renamed_in_tx: list[tuple[str, str]] = []
        self._dropped_in_tx: list[tuple[str, Path]] = []

    def set_schema(self, schema: str) -> None:
        if schema not in self.cluster.schemas:
            raise psycopg.OperationalError(f'schema "{schema}" does not exist')
        self._schema = schema

    def rename_schema_in_tx(self, old_schema: str, new_schema: str) -> None:
        if old_schema not in self.cluster.schemas:
            raise psycopg.OperationalError(f'schema "{old_schema}" does not exist')
        if new_schema in self.cluster.schemas:
            raise psycopg.OperationalError(f'schema "{new_schema}" already exists')
        if old_schema in self._open_conns:
            self._open_conns.pop(old_schema).close()
        old_path = self.cluster.schemas.pop(old_schema)
        new_path = self.cluster.root_dir / f"{new_schema}.sqlite"
        if old_path.exists():
            old_path.rename(new_path)
        self.cluster.schemas[new_schema] = new_path
        self._renamed_in_tx.append((old_schema, new_schema))

    def drop_schema_in_tx(self, schema: str) -> None:
        if schema not in self.cluster.schemas:
            return
        if schema in self._open_conns:
            self._open_conns.pop(schema).close()
        old_path = self.cluster.schemas.pop(schema)
        staged = self.cluster.root_dir / f".staged_drop_{schema}.sqlite"
        if old_path.exists():
            old_path.rename(staged)
        self._dropped_in_tx.append((schema, staged))

    def active_sqlite_conn(self) -> sqlite3.Connection:
        if self._schema not in self._open_conns:
            db_path = self.cluster.schema_db_path(self._schema)
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys=ON")
            self._open_conns[self._schema] = conn
        return self._open_conns[self._schema]

    def cursor(self) -> _FakePostgresCursor:
        return _FakePostgresCursor(self)

    def commit(self) -> None:
        for conn in self._open_conns.values():
            conn.commit()
        for _, staged in self._dropped_in_tx:
            if staged.exists():
                staged.unlink()
        self.created_schemas_in_tx.clear()
        self._renamed_in_tx.clear()
        self._dropped_in_tx.clear()

    def rollback(self) -> None:
        for conn in list(self._open_conns.values()):
            conn.rollback()
        for conn in list(self._open_conns.values()):
            conn.close()
        self._open_conns.clear()

        # Undo transactional DDL in reverse order.
        for schema, staged in reversed(self._dropped_in_tx):
            restored = self.cluster.root_dir / f"{schema}.sqlite"
            if staged.exists():
                staged.rename(restored)
            self.cluster.schemas[schema] = restored
        self._dropped_in_tx.clear()

        for old_schema, new_schema in reversed(self._renamed_in_tx):
            new_path = self.cluster.schemas.pop(new_schema, None)
            old_path = self.cluster.root_dir / f"{old_schema}.sqlite"
            if new_path is not None and new_path.exists():
                new_path.rename(old_path)
            self.cluster.schemas[old_schema] = old_path
        self._renamed_in_tx.clear()

        for schema in reversed(self.created_schemas_in_tx):
            self.cluster.drop_schema(schema)
        self.created_schemas_in_tx.clear()

    def close(self) -> None:
        for conn in self._open_conns.values():
            conn.close()
        self._open_conns.clear()


class FakePostgresCluster:
    """In-process PostgreSQL cluster simulator backed by per-schema SQLite files."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.schemas: dict[str, Path] = {}
        self.connected_urls: list[str] = []
        self.executed_sql: list[str] = []
        self.advisory_locks: list[int] = []
        self.statement_timeouts: list[str] = []
        self.created_schemas: list[str] = []
        self.renamed_schemas: list[tuple[str, str]] = []
        self.dropped_schemas: list[str] = []
        self.search_paths_used: list[str] = []
        self.fail_next_alter_schema: bool = False
        self.fail_next_drop_schema: bool = False
        self.ensure_schema("public")

    def ensure_schema(self, schema: str) -> Path:
        if schema not in self.schemas:
            db_path = self.root_dir / f"{schema}.sqlite"
            self.schemas[schema] = db_path
        return self.schemas[schema]

    def drop_schema(self, schema: str) -> None:
        path = self.schemas.pop(schema, None)
        if path is not None and path.exists():
            path.unlink()

    def schema_db_path(self, schema: str) -> Path:
        if schema not in self.schemas:
            raise psycopg.OperationalError(f'schema "{schema}" does not exist')
        return self.schemas[schema]

    def connect(self, dsn: str) -> _FakePostgresConnection:
        self.connected_urls.append(dsn)
        return _FakePostgresConnection(self, dsn)


@pytest.fixture
def fake_pg_cluster(monkeypatch, tmp_path):
    """Configure settings + injectable factory to run NEXUS against FakePostgresCluster."""
    cluster = FakePostgresCluster(tmp_path / "pg_cluster")
    monkeypatch.setattr(pg_mod, "_connect_factory", cluster.connect)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        "postgres://nexus:secret@ep-demo.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite:///nexus.db")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "DEFAULT_TENANT_SLUG", "default")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "unused_tenants"))
    return cluster


def _sample_ticket_and_brief(ticket_id: str, email: str) -> tuple[TicketContext, TechnicalBrief]:
    ticket = TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body="Checkout fails with 502?",
        created_at=datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc),
        priority="high",
        tags=["checkout"],
    )
    brief = TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=91,
        severity="high",
        affected_service="checkout-api",
        affected_users=14,
        summary="Null pointer dereference on coupon edge case",
        signals_used=["sentry", "github"],
        causal_chain=["11:55 - deploy #412 rolled out", "12:00 - checkout 502 spike"],
        engineer_summary="Guard null coupon payload before lookup in checkout/coupons.py:88.",
        draft_customer_response="We identified a bug in coupon validation and are deploying a fix.",
        recommended_action="Deploy hotfix and notify affected customers.",
        linear_issue_id="ENG-401",
    )
    return ticket, brief


# ---------------------------------------------------------------------------
# Unit tests: URL detection, SQL translator, HybridRow, schema identifier safety
# ---------------------------------------------------------------------------


def test_postgres_url_detection_and_normalization():
    assert is_postgres_url("postgresql://user:pass@host/db")
    assert is_postgres_url("postgres://user:pass@host/db?sslmode=require")
    assert is_postgres_url("POSTGRESQL+PSYCOPG://user:pass@host:5432/db")
    assert not is_postgres_url("sqlite:///data/control.db")
    assert not is_postgres_url("")
    assert not is_postgres_url(None)

    assert (
        normalize_postgres_url("postgres://u:PaSs@neon.tech/db?sslmode=require")
        == "postgresql://u:PaSs@neon.tech/db?sslmode=require"
    )
    assert (
        normalize_postgres_url("postgresql+psycopg://u:p@host/db")
        == "postgresql://u:p@host/db"
    )
    with pytest.raises(ValueError):
        normalize_postgres_url("sqlite:///data/control.db")


def test_translate_sql_preserves_string_literals_and_escapes_percent():
    sql = (
        "SELECT * FROM incidents "
        "WHERE message_body = 'what?' "
        "AND note = 'it''s still?' "
        "AND customer_email LIKE '%foo%' "
        "AND ticket_id = ?"
    )
    translated = translate_sql_for_postgres(sql)
    assert "'what?'" in translated
    assert "'it''s still?'" in translated
    assert "'%%foo%%'" in translated
    assert translated.endswith("AND ticket_id = %s")


def test_translate_sql_comments_and_quoted_identifiers():
    sql = (
        'SELECT "col?" FROM t -- comment with ? and 100%\n'
        "/* block ? and 50% */ WHERE score % 2 = ? AND tag = ?"
    )
    translated = translate_sql_for_postgres(sql)
    assert '"col?"' in translated
    assert "-- comment with ? and 100%%" in translated
    assert "/* block ? and 50%% */" in translated
    assert "score %% 2 = %s AND tag = %s" in translated


def test_translate_sql_insert_or_ignore_and_timestamps_and_begin_immediate():
    ins = translate_sql_for_postgres(
        "INSERT OR IGNORE INTO incidents (ticket_id, msg) VALUES (?, ?);"
    )
    assert ins == (
        "INSERT INTO incidents (ticket_id, msg) VALUES (%s, %s) ON CONFLICT DO NOTHING;"
    )

    already = translate_sql_for_postgres(
        "INSERT OR IGNORE INTO incidents (ticket_id) VALUES (?) ON CONFLICT (ticket_id) DO NOTHING"
    )
    assert already.count("ON CONFLICT") == 1

    literal = translate_sql_for_postgres(
        "SELECT 'INSERT OR IGNORE INTO foo' FROM incidents WHERE id = ?"
    )
    assert "ON CONFLICT" not in literal
    assert "'INSERT OR IGNORE INTO foo'" in literal

    t1 = translate_sql_for_postgres(
        "UPDATE ticket_reviews SET resolved_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE ticket_id = ?"
    )
    assert "to_char(clock_timestamp() AT TIME ZONE 'UTC'" in t1
    assert "strftime" not in t1
    assert t1.endswith("WHERE ticket_id = %s")

    t2 = translate_sql_for_postgres(
        "UPDATE ticket_reviews SET resolved_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE ticket_id = ?"
    )
    assert "to_char(clock_timestamp() AT TIME ZONE 'UTC'" in t2
    assert "strftime" not in t2

    dt_sql = translate_sql_for_postgres("SELECT datetime('now') AS ts")
    assert dt_sql == (
        "SELECT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')) AS ts"
    )

    assert translate_sql_for_postgres("BEGIN IMMEDIATE") == (
        f"SELECT pg_advisory_xact_lock({CONTROL_ADVISORY_LOCK_KEY})"
    )
    assert translate_sql_for_postgres("  begin   immediate ; ") == (
        f"SELECT pg_advisory_xact_lock({CONTROL_ADVISORY_LOCK_KEY})"
    )


def test_hybrid_row_mapping_and_sequence_access():
    row = HybridRow(["id", "slug", "count"], [7, "acme", 42])
    assert row["id"] == 7
    assert row["slug"] == "acme"
    assert row[0] == 7
    assert row[1] == "acme"
    assert row[-1] == 42
    assert "slug" in row
    assert "missing" not in row
    assert len(row) == 3
    assert list(row.keys()) == ["id", "slug", "count"]
    assert dict(row) == {"id": 7, "slug": "acme", "count": 42}


def test_postgres_tenant_schema_injective_and_identifier_safety():
    # Injective across hyphen, underscore, and case differences
    s_hyphen = postgres_tenant_schema("ten-a")
    s_under = postgres_tenant_schema("ten_a")
    s_upper = postgres_tenant_schema("Ten_A")
    assert len({s_hyphen, s_under, s_upper}) == 3
    for schema in (s_hyphen, s_under, s_upper):
        assert re.fullmatch(r"[a-z][a-z0-9_]{1,62}", schema)
        assert len(schema) <= 56

    # Deterministic for the same tenant_id
    assert postgres_tenant_schema("ten-a") == s_hyphen

    # Even maximum-length 64-char tenant IDs stay within Postgres 63-char limit
    long_schema = postgres_tenant_schema("a" * 64)
    assert len(long_schema) <= 56
    assert re.fullmatch(r"[a-z][a-z0-9_]{1,62}", long_schema)

    # Archived schema names also stay strictly <= 63 chars and valid
    archived = postgres_archived_tenant_schema(long_schema, stamp="20261227t210500z")
    assert len(archived) <= 63
    assert archived.startswith("archived_")
    assert archived.endswith("_20261227t210500z")
    assert re.fullmatch(r"[a-z][a-z0-9_]{1,62}", archived)

    assert quote_pg_identifier(s_under) == f'"{s_under}"'
    assert quote_pg_identifier("public") == '"public"'

    for unsafe in [
        'acme"; DROP TABLE tenants; --',
        "../secret",
        "tenant with spaces",
        "bad.dot",
        "bad'quote",
        "",
    ]:
        with pytest.raises((TenantNotFoundError, ValueError)):
            postgres_tenant_schema(unsafe)

    for unsafe_ident in ['foo"bar', "123start", "UPPER", "has-dash", ""]:
        with pytest.raises(ValueError):
            quote_pg_identifier(unsafe_ident)


# ---------------------------------------------------------------------------
# End-to-end tests against FakePostgresCluster
# ---------------------------------------------------------------------------


def test_postgres_init_db_migrations_and_neon_url_normalization(fake_pg_cluster):
    assert is_postgres_control_db()
    assert is_postgres_tenant_db()
    assert control_db_exists()

    first = init_db()
    assert first["control"].applied == (
        "0001_initial",
        "0002_admin_sessions",
        "0003_jobs_backoff",
        "0004_outbound_and_quotas",
        "0005_totp_oidc",
    )
    assert first["control"].current_version == "0005_totp_oidc"
    assert len(first["tenants"]) == 1

    assert all(
        url.startswith("postgresql://") and "sslmode=require" in url
        for url in fake_pg_cluster.connected_urls
    )
    assert CONTROL_ADVISORY_LOCK_KEY in fake_pg_cluster.advisory_locks

    second = init_db()
    assert second["control"].applied == ()
    assert second["control"].total_versions == first["control"].total_versions

    default_tenant = get_tenant_by_slug("default")
    assert default_tenant is not None
    default_schema = postgres_tenant_schema(default_tenant.id)
    assert default_schema in fake_pg_cluster.schemas


def test_postgres_injective_tenant_schemas_prevent_hyphen_underscore_collision(
    fake_pg_cluster,
):
    """Regression test for Critical #1: ten-a and ten_a must never share a schema."""
    init_db()

    t_hyphen, _ = create_tenant("alpha-one", "Alpha Hyphen", tenant_id="ten-a")
    t_under, _ = create_tenant("alpha-two", "Alpha Underscore", tenant_id="ten_a")

    schema_hyphen = postgres_tenant_schema(t_hyphen.id)
    schema_under = postgres_tenant_schema(t_under.id)
    assert schema_hyphen != schema_under
    assert schema_hyphen in fake_pg_cluster.schemas
    assert schema_under in fake_pg_cluster.schemas

    ticket_h, brief_h = _sample_ticket_and_brief("TKT-HYPHEN-1", "h@alpha.io")
    ticket_u, brief_u = _sample_ticket_and_brief("TKT-UNDER-1", "u@alpha.io")
    with tenant_context(t_hyphen.id):
        save_brief(ticket_h, brief_h)
    with tenant_context(t_under.id):
        save_brief(ticket_u, brief_u)

    # Strictly isolated in both directions
    with tenant_context(t_hyphen.id):
        assert ticket_exists("TKT-HYPHEN-1")
        assert not ticket_exists("TKT-UNDER-1")
    with tenant_context(t_under.id):
        assert ticket_exists("TKT-UNDER-1")
        assert not ticket_exists("TKT-HYPHEN-1")

    # Permanently deleting ten-a leaves ten_a and its data intact
    delete_tenant(t_hyphen.id, archive=False)
    assert schema_hyphen not in fake_pg_cluster.schemas
    assert schema_under in fake_pg_cluster.schemas
    with tenant_context(t_under.id):
        assert ticket_exists("TKT-UNDER-1")
        assert get_brief_by_ticket_id("TKT-UNDER-1") is not None


def test_postgres_tenant_schema_isolation_and_export(fake_pg_cluster):
    init_db()

    acme, acme_mig = create_tenant("acme", "Acme Corp")
    globex, globex_mig = create_tenant("globex", "Globex Inc")

    acme_schema = postgres_tenant_schema(acme.id)
    globex_schema = postgres_tenant_schema(globex.id)
    assert acme_schema != globex_schema
    assert acme_mig.current_version == "0001_initial"
    assert globex_mig.current_version == "0001_initial"

    ticket, brief = _sample_ticket_and_brief("TKT-PG-1", "alice@acme.io")
    with tenant_context(acme.id):
        save_brief(ticket, brief)
        save_brief(ticket, brief)
        assert ticket_exists("TKT-PG-1")
        loaded = get_brief_by_ticket_id("TKT-PG-1")
        assert loaded is not None
        assert loaded["root_cause"] == "known_bug"
        recent = get_recent_briefs()
        assert len(recent) == 1
        assert recent[0]["ticket_id"] == "TKT-PG-1"
        assert get_stats("severity") == {"high": 1}
        assert get_avg_confidence() == 91.0

    with tenant_context(globex.id):
        assert not ticket_exists("TKT-PG-1")
        assert get_brief_by_ticket_id("TKT-PG-1") is None
        assert get_recent_briefs() == []
        assert get_avg_confidence() == 0.0

    with get_session(tenant_id=acme.id) as db:
        row = db.execute(
            "SELECT ticket_id FROM incidents WHERE ticket_id = ?",
            ("TKT-PG-1",),
        ).fetchone()
        assert row is not None and row["ticket_id"] == "TKT-PG-1"

    exported = export_tenant_data(acme.id, admin_id="adm_test")
    assert len(exported["incidents"]) == 1
    assert exported["incidents"][0]["ticket_id"] == "TKT-PG-1"

    update_tenant_status(globex.id, "suspended")
    with pytest.raises(TenantStatusError):
        with get_session(tenant_id=globex.id):
            pass


def test_postgres_delete_tenant_archive_drop_and_atomic_rollback(fake_pg_cluster):
    """Regression test for Major #4: archive=True renames, archive=False drops, errors roll back atomically."""
    init_db()

    t_archive, _ = create_tenant("keep-archive", "Archive Corp")
    t_drop, _ = create_tenant("purge-me", "Purge Corp")
    t_fail, _ = create_tenant("fail-del", "Fail Corp")

    schema_archive = postgres_tenant_schema(t_archive.id)
    schema_drop = postgres_tenant_schema(t_drop.id)
    schema_fail = postgres_tenant_schema(t_fail.id)

    # (a) archive=True renames and preserves the tenant schema
    res_archive = delete_tenant(t_archive.id, archive=True)
    assert res_archive["status"] == "deleted"
    assert res_archive["archived"] is True
    assert res_archive["data_removed"] is True
    archived_schema = res_archive["archived_path"]
    assert archived_schema is not None
    assert archived_schema.startswith("archived_")
    assert len(archived_schema) <= 63
    assert schema_archive not in fake_pg_cluster.schemas
    assert archived_schema in fake_pg_cluster.schemas
    assert (schema_archive, archived_schema) in fake_pg_cluster.renamed_schemas
    assert schema_archive not in fake_pg_cluster.dropped_schemas

    # (b) archive=False permanently drops the tenant schema
    res_drop = delete_tenant(t_drop.id, archive=False)
    assert res_drop["status"] == "deleted"
    assert res_drop["archived"] is False
    assert res_drop["archived_path"] is None
    assert res_drop["data_removed"] is True
    assert schema_drop in fake_pg_cluster.dropped_schemas
    assert schema_drop not in fake_pg_cluster.schemas

    # (c) Failure during ALTER SCHEMA rolls back tenants.status atomically
    fake_pg_cluster.fail_next_alter_schema = True
    with pytest.raises(psycopg.OperationalError, match="simulated ALTER SCHEMA failure"):
        delete_tenant(t_fail.id, archive=True)

    still_active = get_tenant_by_id(t_fail.id)
    assert still_active is not None
    assert still_active.status == "active"
    assert still_active.deleted_at is None
    assert schema_fail in fake_pg_cluster.schemas


def test_postgres_create_tenant_relies_on_transactional_rollback_without_unlocked_drop(
    fake_pg_cluster,
    monkeypatch,
    tmp_path,
):
    """Regression test for Major #3: failed migration rolls back CREATE SCHEMA transactionally with no unlocked DROP."""
    init_db()

    # Point tenant Postgres migrations to a dir with an invalid SQL statement so
    # run_postgres_migrations creates the schema inside its tx and then fails.
    bad_dir = tmp_path / "bad_tenant_migrations"
    bad_dir.mkdir()
    (bad_dir / "0001_broken.sql").write_text(
        "CREATE TABLE ok_table (id TEXT PRIMARY KEY);\nINVALID SYNTAX BOOM;",
        encoding="utf-8",
    )
    monkeypatch.setattr(mig_mod, "POSTGRES_TENANT_MIGRATIONS_DIR", bad_dir)

    with pytest.raises(psycopg.OperationalError):
        create_tenant("broken-co", "Broken Co", tenant_id="ten_broken1")

    expected_schema = postgres_tenant_schema("ten_broken1")
    # Transactional rollback removed the uncommitted schema without an unlocked DROP SCHEMA
    assert expected_schema not in fake_pg_cluster.schemas
    assert fake_pg_cluster.dropped_schemas == []
    pending = get_tenant_by_slug("broken-co")
    assert pending is not None and pending.status == "pending"


def test_postgres_tenant_secrets_and_provider_settings_without_sqlite_file(
    fake_pg_cluster,
    monkeypatch,
    tmp_path,
):
    """Regression test for Major #2: secrets and provider settings work on Postgres with no SQLite DB."""
    key_file = tmp_path / "master.key"
    key_file.write_bytes(os.urandom(32))
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(key_file))
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", False)

    init_db()
    tenant, _ = create_tenant("sec-co", "Secret Co")

    updated_settings = update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_slack_enabled": True,
            "slack_channel": "#pg-escalations",
        },
    )
    assert updated_settings["outbound_slack_enabled"] is True

    fetched_settings = get_tenant_provider_settings(tenant.id)
    assert fetched_settings["slack_channel"] == "#pg-escalations"

    save_tenant_secret(tenant.id, "slack", "xoxb-postgres-test-secret")
    listed = list_tenant_secrets(tenant.id)
    assert len(listed) == 1
    assert listed[0].provider == "slack"
    assert get_tenant_secret(tenant.id, "slack") == "xoxb-postgres-test-secret"
    assert delete_tenant_secret(tenant.id, "slack") is True
    assert get_tenant_secret(tenant.id, "slack") is None


def test_postgres_readiness_timeouts_and_nonblocking_ready_endpoint(
    fake_pg_cluster,
    monkeypatch,
):
    """Regression test for Major #5: short timeouts + asyncio.to_thread in /ready."""
    # Before migrations, schema is missing
    ok_before, detail_before = readiness.check_database()
    assert not ok_before
    assert detail_before == "schema_missing"
    assert "2000" in fake_pg_cluster.statement_timeouts

    migrate_control_db()

    ok_db, detail_db = readiness.check_database()
    assert ok_db is True
    assert detail_db == "ok"

    ok_dir, detail_dir = readiness.check_data_directory()
    assert ok_dir is True
    assert detail_dir == "postgres_managed"

    ok_disk, detail_disk = readiness.check_disk_space()
    assert ok_disk is True
    assert "MB free" in detail_disk

    # Verify connect_timeout=2 is forwarded when psycopg.connect is called directly
    captured_kwargs: dict[str, Any] = {}

    def _spy_connect(dsn: str, **kwargs):
        captured_kwargs.update(kwargs)
        return fake_pg_cluster.connect(dsn)

    monkeypatch.setattr(pg_mod, "_connect_factory", None)
    monkeypatch.setattr(psycopg, "connect", _spy_connect)
    ok_spy, detail_spy = readiness.check_database()
    assert ok_spy is True
    assert detail_spy == "ok"
    assert captured_kwargs.get("connect_timeout") == 2

    # Exercise async /ready endpoint using asyncio.to_thread
    monkeypatch.setattr(pg_mod, "_connect_factory", fake_pg_cluster.connect)
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", False)
    app = create_app()
    client = TestClient(app)
    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["checks"]["database"] == {"ok": True, "detail": "ok"}
    assert body["checks"]["data_directory"] == {
        "ok": True,
        "detail": "postgres_managed",
    }


def test_health_backend_selective_filesystem_checks(monkeypatch, tmp_path):
    """Regression test for Minor #6: SQLite control + Postgres tenant ignores unusable TENANTS_DATA_DIR."""
    control_db = tmp_path / "ctrl" / "control.db"
    # Place a regular file where TENANTS_DATA_DIR points so mkdir() would fail if checked
    unusable_tenants_dir = tmp_path / "not_a_dir"
    unusable_tenants_dir.write_text("blocker", encoding="utf-8")

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{control_db}")
    monkeypatch.setattr(
        settings,
        "DATABASE_URL",
        "postgresql://nexus:secret@ep-demo.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(unusable_tenants_dir))

    assert not is_postgres_control_db()
    assert is_postgres_tenant_db()

    ok_dir, detail_dir = readiness.check_data_directory()
    assert ok_dir is True
    assert detail_dir == "ok"

    ok_disk, detail_disk = readiness.check_disk_space()
    assert ok_disk is True
    assert "MB free" in detail_disk


def test_postgres_create_platform_admin_initializes_fresh_unmigrated_db(fake_pg_cluster):
    """Regression test for Minor #7: create_platform_admin works directly on a fresh Postgres DB."""
    admin = create_platform_admin("bootstrap@nexus.dev", "SuperStrongPassword!123")
    assert admin.email == "bootstrap@nexus.dev"
    assert admin.status == "active"


def test_postgres_middleware_returns_503_on_database_outage(fake_pg_cluster, monkeypatch):
    """Regression test for Minor #8: Postgres operational errors in middleware yield HTTP 503."""
    init_db()

    def _pg_down(_host):
        raise psycopg.OperationalError("connection to server lost")

    monkeypatch.setattr("tenants.middleware.resolve_tenant_for_host", _pg_down)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "nexus.example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "*.nexus.example.com,nexus.example.com")

    app = create_app()
    client = TestClient(app)
    resp = client.get("/history", headers={"host": "acme.nexus.example.com"})
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Database temporarily unavailable"}


def test_postgres_control_session_advisory_lock_and_cross_module_flows(fake_pg_cluster):
    init_db()
    tenant, _ = create_tenant("acme", "Acme Corp")

    locks_before = len(fake_pg_cluster.advisory_locks)
    with get_control_session(immediate=True) as conn:
        row = conn.execute("SELECT slug FROM tenants WHERE id = ?", (tenant.id,)).fetchone()
        assert row is not None and row["slug"] == "acme"
    assert len(fake_pg_cluster.advisory_locks) == locks_before + 1
    assert fake_pg_cluster.advisory_locks[-1] == CONTROL_ADVISORY_LOCK_KEY

    admin = create_platform_admin("ops@nexus.dev", "SuperStrongPassword!123")
    assert admin.email == "ops@nexus.dev"
    with pytest.raises(ValueError, match="already exists"):
        create_platform_admin("ops@nexus.dev", "AnotherPassword!123")

    first_receipt, created = reserve_outbound_delivery(
        tenant.id,
        "TKT-OUT-1",
        "intercom_note",
        "intercom:conversation:TKT-OUT-1",
        request_id="req-pg-0001",
        payload_hash="hash-1",
    )
    assert created is True
    replay_receipt, created_again = reserve_outbound_delivery(
        tenant.id,
        "TKT-OUT-1",
        "intercom_note",
        "intercom:conversation:TKT-OUT-1",
        request_id="req-pg-0001",
        payload_hash="hash-1",
    )
    assert created_again is False
    assert replay_receipt.id == first_receipt.id
    deliveries = list_outbound_deliveries(tenant.id)
    assert len(deliveries) == 1
    assert deliveries[0]["id"] == first_receipt.id

    job, job_created = enqueue_job(
        tenant.id,
        "TKT-JOB-1",
        {"ticket_id": "TKT-JOB-1", "customer_email": "c@acme.io"},
    )
    assert job_created is True
    claimed = claim_next_job("worker-pg-1")
    assert claimed is not None and claimed.id == job.id
    done = complete_job(job.id, worker_id="worker-pg-1", expected_attempts=1)
    assert done is not None and done.status == "completed"

    ticket, brief = _sample_ticket_and_brief("TKT-ACT-1", "bob@acme.io")
    with tenant_context(tenant.id):
        save_brief(ticket, brief)
        with get_session() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE ticket_reviews
                   SET resolved_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE ticket_id = ?""",
                ("TKT-ACT-1",),
            )
            check = db.execute(
                "SELECT resolved_at FROM ticket_reviews WHERE ticket_id = ?",
                ("TKT-ACT-1",),
            ).fetchone()
            assert check is not None and check["resolved_at"] is not None


def test_sqlite_to_postgres_migration_per_tenant_schema_readable_by_runtime(
    monkeypatch,
    tmp_path,
):
    """Regression test for Major #9: --schema-mode per-tenant migrates SQLite tenant DB into runtime schema."""
    # Step 1: Populate a real SQLite tenant database.
    sqlite_control = tmp_path / "sqlite_src" / "control.db"
    sqlite_tenants = tmp_path / "sqlite_src" / "tenants"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{sqlite_control}")
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'unused.db'}")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(sqlite_tenants))
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")

    init_db()
    sqlite_tenant, _ = create_tenant("migrate-co", "Migrate Co", tenant_id="ten_mig_01")
    ticket, brief = _sample_ticket_and_brief("TKT-MIG-42", "migrated@acme.io")
    with tenant_context(sqlite_tenant.id):
        save_brief(ticket, brief)
        with get_session() as db:
            db.execute(
                """INSERT INTO review_actions
                   (request_id, ticket_id, action, content, destination)
                   VALUES (?, ?, ?, ?, ?)""",
                ("req-mig-0001", "TKT-MIG-42", "note", "Migrated note", "intercom"),
            )
    source_sqlite_path = tenant_db_path(sqlite_tenant.id)
    assert source_sqlite_path.exists()

    # Step 2: Switch to PostgreSQL runtime backed by FakePostgresCluster.
    cluster = FakePostgresCluster(tmp_path / "pg_target")
    monkeypatch.setattr(pg_mod, "_connect_factory", cluster.connect)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        "postgresql://nexus:secret@ep-demo.neon.tech/neondb?sslmode=require",
    )
    init_db()
    # Register the tenant row in Postgres control DB with matching tenant_id
    create_tenant("migrate-co", "Migrate Co", tenant_id="ten_mig_01")

    # Step 3: Run migrate_sqlite_to_postgres in per-tenant schema mode + SQL export check.
    sql_export = tmp_path / "per_tenant_export.sql"
    target_conn = cluster.connect("postgresql://nexus:secret@ep-demo.neon.tech/neondb")
    try:
        report = migrate_tenant_sqlite_to_postgres(
            source_sqlite=source_sqlite_path,
            tenant_id="ten_mig_01",
            schema_mode="per-tenant",
            output_sql=sql_export,
            target_conn=target_conn,
            verify=True,
        )
    finally:
        target_conn.close()

    expected_schema = postgres_tenant_schema("ten_mig_01")
    assert report.schema_mode == "per-tenant"
    assert report.target_schema == expected_schema
    assert report.verification is not None and report.verification.verified is True
    exported_sql = sql_export.read_text(encoding="utf-8")
    assert f'CREATE SCHEMA IF NOT EXISTS "{expected_schema}";' in exported_sql
    assert f'SET LOCAL search_path TO "{expected_schema}";' in exported_sql

    # Step 4: Verify migrated tickets and review_actions are immediately readable via db/session.py + db/ops.py!
    with tenant_context("ten_mig_01"):
        assert ticket_exists("TKT-MIG-42")
        loaded_brief = get_brief_by_ticket_id("TKT-MIG-42")
        assert loaded_brief is not None
        assert loaded_brief["affected_service"] == "checkout-api"
        recent = get_recent_briefs()
        assert len(recent) == 1
        assert recent[0]["ticket_id"] == "TKT-MIG-42"
        assert len(recent[0]["actions"]) == 1
        assert recent[0]["actions"][0]["request_id"] == "req-mig-0001"
