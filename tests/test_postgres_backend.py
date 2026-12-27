"""Comprehensive tests for dual-backend PostgreSQL + SQLite storage (Issue #60)."""

from __future__ import annotations

import datetime
import re
import sqlite3
from pathlib import Path
from typing import Any

import psycopg
import pytest

from admin.auth import create_platform_admin
from admin.service import export_tenant_data
from config import settings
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
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from security import health as readiness
from tenants.context import tenant_context
from tenants.errors import TenantNotFoundError, TenantStatusError
from tenants.service import (
    create_tenant,
    delete_tenant,
    get_tenant_by_slug,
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
_SET_SEARCH_PATH_RE = re.compile(
    r'\ASET\s+LOCAL\s+search_path\s+TO\s+"?([a-z][a-z0-9_]{0,62})"?\s*;?\Z',
    re.IGNORECASE,
)
_ADVISORY_LOCK_RE = re.compile(
    r"\ASELECT\s+pg_advisory_xact_lock\(\s*(\d+)\s*\)\s*;?\Z",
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

    # Emulate PostgreSQL DDL & timestamp expressions on SQLite backend.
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

    # Convert psycopg pyformat placeholders (`%s` -> `?`, `%%` -> `%`) when params supplied.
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

        m = _CREATE_SCHEMA_RE.match(stripped)
        if m is not None:
            schema = m.group(1)
            self._pg_conn.cluster.ensure_schema(schema)
            self._pg_conn.cluster.created_schemas.append(schema)
            self._delegate = _MemoryResultCursor((), [])
            return

        m = _DROP_SCHEMA_RE.match(stripped)
        if m is not None:
            schema = m.group(1)
            self._pg_conn.cluster.drop_schema(schema)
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
    """DB-API connection bound to a FakePostgresCluster with schema switching."""

    def __init__(self, cluster: FakePostgresCluster, dsn: str) -> None:
        self.cluster = cluster
        self.dsn = dsn
        self._schema = "public"
        self._open_conns: dict[str, sqlite3.Connection] = {}

    def set_schema(self, schema: str) -> None:
        if schema not in self.cluster.schemas:
            raise psycopg.OperationalError(f'schema "{schema}" does not exist')
        self._schema = schema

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

    def rollback(self) -> None:
        for conn in self._open_conns.values():
            conn.rollback()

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
        self.created_schemas: list[str] = []
        self.dropped_schemas: list[str] = []
        self.search_paths_used: list[str] = []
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

    # Does not duplicate ON CONFLICT if already present
    already = translate_sql_for_postgres(
        "INSERT OR IGNORE INTO incidents (ticket_id) VALUES (?) ON CONFLICT (ticket_id) DO NOTHING"
    )
    assert already.count("ON CONFLICT") == 1

    # Does not rewrite INSERT OR IGNORE inside a string literal
    literal = translate_sql_for_postgres(
        "SELECT 'INSERT OR IGNORE INTO foo' FROM incidents WHERE id = ?"
    )
    assert "ON CONFLICT" not in literal
    assert "'INSERT OR IGNORE INTO foo'" in literal

    # strftime with and without space after comma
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

    # datetime('now')
    dt_sql = translate_sql_for_postgres("SELECT datetime('now') AS ts")
    assert dt_sql == (
        "SELECT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')) AS ts"
    )

    # BEGIN IMMEDIATE translates cleanly to advisory lock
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


def test_postgres_tenant_schema_and_identifier_safety():
    assert postgres_tenant_schema("ten_abc123") == "tenant_ten_abc123"
    assert postgres_tenant_schema("Ten-ABC_99") == "tenant_ten_abc_99"
    assert quote_pg_identifier("tenant_ten_abc123") == '"tenant_ten_abc123"'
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

    # Rejects identifier that would exceed PostgreSQL's 63-byte NAMEDATALEN limit
    with pytest.raises(ValueError):
        postgres_tenant_schema("a" * 58)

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

    # URL normalization converted postgres:// -> postgresql:// for psycopg3
    assert all(
        url.startswith("postgresql://") and "sslmode=require" in url
        for url in fake_pg_cluster.connected_urls
    )
    assert CONTROL_ADVISORY_LOCK_KEY in fake_pg_cluster.advisory_locks

    # Second run is strictly idempotent
    second = init_db()
    assert second["control"].applied == ()
    assert second["control"].total_versions == first["control"].total_versions

    default_tenant = get_tenant_by_slug("default")
    assert default_tenant is not None
    default_schema = postgres_tenant_schema(default_tenant.id)
    assert default_schema in fake_pg_cluster.schemas


def test_postgres_tenant_schema_isolation_and_delete_cascade(fake_pg_cluster):
    init_db()

    acme, acme_mig = create_tenant("acme", "Acme Corp")
    globex, globex_mig = create_tenant("globex", "Globex Inc")

    acme_schema = postgres_tenant_schema(acme.id)
    globex_schema = postgres_tenant_schema(globex.id)
    assert acme_schema != globex_schema
    assert acme_schema in fake_pg_cluster.schemas
    assert globex_schema in fake_pg_cluster.schemas
    assert acme_mig.current_version == "0001_initial"
    assert globex_mig.current_version == "0001_initial"

    ticket, brief = _sample_ticket_and_brief("TKT-PG-1", "alice@acme.io")
    with tenant_context(acme.id):
        save_brief(ticket, brief)
        # Idempotent duplicate save via INSERT OR IGNORE -> ON CONFLICT DO NOTHING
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

    # Globex schema cannot see Acme's brief
    with tenant_context(globex.id):
        assert not ticket_exists("TKT-PG-1")
        assert get_brief_by_ticket_id("TKT-PG-1") is None
        assert get_recent_briefs() == []
        assert get_avg_confidence() == 0.0

    # Explicit tenant_id routing in get_session(tenant_id=...)
    with get_session(tenant_id=acme.id) as db:
        row = db.execute(
            "SELECT ticket_id FROM incidents WHERE ticket_id = ?",
            ("TKT-PG-1",),
        ).fetchone()
        assert row is not None and row["ticket_id"] == "TKT-PG-1"

    # Admin data export reads from Postgres tenant schema cleanly
    exported = export_tenant_data(acme.id, admin_id="adm_test")
    assert len(exported["incidents"]) == 1
    assert exported["incidents"][0]["ticket_id"] == "TKT-PG-1"

    # Suspended tenant cannot open a tenant session
    update_tenant_status(globex.id, "suspended")
    with pytest.raises(TenantStatusError):
        with get_session(tenant_id=globex.id):
            pass

    # Deleting Acme executes DROP SCHEMA ... CASCADE and removes its schema
    deletion = delete_tenant(acme.id)
    assert deletion["status"] == "deleted"
    assert deletion["archived"] is False
    assert deletion["data_removed"] is True
    assert acme_schema in fake_pg_cluster.dropped_schemas
    assert acme_schema not in fake_pg_cluster.schemas
    # Globex schema remains untouched
    assert globex_schema in fake_pg_cluster.schemas


def test_postgres_create_tenant_rolls_back_schema_on_migration_failure(
    fake_pg_cluster,
    monkeypatch,
):
    init_db()

    def _boom(*args, **kwargs):
        # Simulate failure after schema creation
        schema = postgres_tenant_schema(kwargs["tenant_id"])
        fake_pg_cluster.ensure_schema(schema)
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr("tenants.service.migrate_tenant_db", _boom)

    with pytest.raises(RuntimeError, match="simulated migration failure"):
        create_tenant("broken-co", "Broken Co", tenant_id="ten_broken1")

    expected_schema = postgres_tenant_schema("ten_broken1")
    assert expected_schema in fake_pg_cluster.dropped_schemas
    assert expected_schema not in fake_pg_cluster.schemas
    pending = get_tenant_by_slug("broken-co")
    assert pending is not None and pending.status == "pending"


def test_postgres_health_checks(fake_pg_cluster):
    # Before migrations, schema is missing
    ok_before, detail_before = readiness.check_database()
    assert not ok_before
    assert detail_before == "schema_missing"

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


def test_postgres_control_session_advisory_lock_and_cross_module_flows(fake_pg_cluster):
    init_db()
    tenant, _ = create_tenant("acme", "Acme Corp")

    locks_before = len(fake_pg_cluster.advisory_locks)
    with get_control_session(immediate=True) as conn:
        row = conn.execute("SELECT slug FROM tenants WHERE id = ?", (tenant.id,)).fetchone()
        assert row is not None and row["slug"] == "acme"
    assert len(fake_pg_cluster.advisory_locks) == locks_before + 1
    assert fake_pg_cluster.advisory_locks[-1] == CONTROL_ADVISORY_LOCK_KEY

    # Platform admin duplicate email raises ValueError via DATABASE_INTEGRITY_ERRORS
    admin = create_platform_admin("ops@nexus.dev", "SuperStrongPassword!123")
    assert admin.email == "ops@nexus.dev"
    with pytest.raises(ValueError, match="already exists"):
        create_platform_admin("ops@nexus.dev", "AnotherPassword!123")

    # Outbound reservation + replay via SAVEPOINT & DATABASE_INTEGRITY_ERRORS + id DESC ordering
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

    # Durable job queue enqueue/claim/complete on Postgres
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

    # BEGIN IMMEDIATE + strftime inside tenant session (as used by api/actions.py)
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
