"""Tests for control DB, ordered migrations, and strict per-tenant SQLite isolation."""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from config import settings
from db import ops
from db.control import (
    control_database_path,
    get_control_session,
    init_control_db,
    sqlite_path_from_url,
)
from db.migrations import (
    get_applied_migrations,
    main as migrations_cli_main,
    migrate_all_tenants,
    migrate_control_db,
    migrate_tenant_db,
    run_migrations,
)
from db.models import CONTROL_REQUIRED_TABLES, TENANT_REQUIRED_TABLES
from db.session import get_session, init_db
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from tenants.context import (
    clear_tenant_context,
    get_current_tenant,
    tenant_context,
)
from tenants.errors import (
    InvalidTenantSlugError,
    TenantContextError,
    TenantNotFoundError,
    TenantStatusError,
)
from tenants.service import (
    create_tenant,
    delete_tenant,
    get_tenant_by_id,
    get_tenant_by_slug,
    set_custom_domain,
    tenant_db_path,
    tenant_dir_path,
    update_tenant_status,
)
from tenants.slugs import RESERVED_SLUGS, is_valid_slug, validate_slug, validate_tenant_id

EXPECTED_RESERVED_SLUGS = (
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
)


def _make_ticket(ticket_id: str, email: str, body: str) -> TicketContext:
    return TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body=body,
        created_at=datetime.datetime(2026, 1, 15, 10, 0, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=["billing"],
    )


def _make_brief(
    *,
    root_cause: str,
    severity: str,
    service: str,
    confidence: int,
    summary: str,
) -> TechnicalBrief:
    return TechnicalBrief(
        root_cause=root_cause,
        confidence_pct=confidence,
        severity=severity,
        affected_service=service,
        affected_users=12,
        summary=summary,
        signals_used=["sentry"],
        causal_chain=["10:00 - error observed"],
        engineer_summary=summary,
        draft_customer_response="We are investigating.",
        recommended_action="Check logs.",
        linear_issue_id=None,
    )


@pytest.fixture(autouse=True)
def clean_multitenant_env(monkeypatch, tmp_path):
    """Start every isolation test with a fresh control DB and no active tenant context."""
    clear_tenant_context()
    control_path = tmp_path / "mt_control.db"
    tenants_dir = tmp_path / "mt_tenants"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{control_path}")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tenants_dir))
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "example.com,*.example.com,testserver")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    init_control_db()
    yield
    clear_tenant_context()


def test_sqlite_path_from_url_handles_relative_and_absolute_paths():
    assert sqlite_path_from_url("sqlite:///data/control.db") == Path("data/control.db")
    assert sqlite_path_from_url("sqlite:////data/control.db") == Path("/data/control.db")
    with pytest.raises(ValueError):
        sqlite_path_from_url("sqlite:///:memory:")


def test_control_db_schema_pragmas_and_isolation_from_tenant_context():
    assert get_current_tenant() is None

    with get_control_session() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

    assert journal_mode.lower() == "wal"
    assert foreign_keys == 1
    assert CONTROL_REQUIRED_TABLES.issubset(tables)

    # Verify status CHECK constraint on tenants table.
    with pytest.raises(sqlite3.IntegrityError):
        with get_control_session() as conn:
            conn.execute(
                """INSERT INTO tenants (id, slug, display_name, status)
                   VALUES ('ten_bad', 'bad-status', 'Bad', 'invalid_status')"""
            )


def test_control_and_tenant_migrations_are_idempotent_and_report_versions(tmp_path):
    fresh_control = tmp_path / "fresh_control.db"
    first = migrate_control_db(fresh_control)
    second = migrate_control_db(fresh_control)

    assert first.applied == (
        "0001_initial",
        "0002_admin_sessions",
        "0003_jobs_backoff",
        "0004_outbound_and_quotas",
        "0005_totp_oidc",
    )
    assert first.current_version == "0005_totp_oidc"
    assert second.applied == ()
    assert second.current_version == "0005_totp_oidc"
    assert get_applied_migrations(fresh_control) == [
        "0001_initial",
        "0002_admin_sessions",
        "0003_jobs_backoff",
        "0004_outbound_and_quotas",
        "0005_totp_oidc",
    ]

    fresh_tenant = tmp_path / "fresh_tenant.db"
    t_first = migrate_tenant_db(fresh_tenant, tenant_id="ten_demo")
    t_second = migrate_tenant_db(fresh_tenant, tenant_id="ten_demo")

    assert t_first.applied == ("0001_initial",)
    assert t_first.current_version == "0001_initial"
    assert t_second.applied == ()
    assert t_second.current_version == "0001_initial"

    conn = sqlite3.connect(fresh_tenant)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        conn.close()

    assert TENANT_REQUIRED_TABLES.issubset(tables)
    assert {
        "idx_incidents_customer",
        "idx_incidents_service",
        "idx_incidents_cause",
    }.issubset(indexes)


def test_ordered_migration_runner_applies_new_files_and_rolls_back_on_error(tmp_path):
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    (mig_dir / "0001_create.sql").write_text(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
    )
    db_file = tmp_path / "ordered.db"

    r1 = run_migrations(db_file, mig_dir, target="test")
    assert r1.applied == ("0001_create",)
    assert r1.current_version == "0001_create"

    conn = sqlite3.connect(db_file)
    conn.execute("INSERT INTO items (name) VALUES ('kept')")
    conn.commit()
    conn.close()

    (mig_dir / "0002_add_col.sql").write_text(
        "ALTER TABLE items ADD COLUMN tag TEXT DEFAULT 'v2';\n"
    )
    r2 = run_migrations(db_file, mig_dir, target="test")
    assert r2.applied == ("0002_add_col",)
    assert r2.current_version == "0002_add_col"

    # A failing migration must roll back without recording itself.
    (mig_dir / "0003_broken.sql").write_text(
        "CREATE TABLE partial_table (id INTEGER PRIMARY KEY);\n"
        "INVALID SQL STATEMENT;\n"
    )
    with pytest.raises(sqlite3.OperationalError):
        run_migrations(db_file, mig_dir, target="test")

    assert get_applied_migrations(db_file) == ["0001_create", "0002_add_col"]
    conn = sqlite3.connect(db_file)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        row = conn.execute("SELECT name, tag FROM items").fetchone()
    finally:
        conn.close()
    assert "partial_table" not in tables
    assert row == ("kept", "v2")


def test_migrations_cli_runs_and_reports_versions(capsys):
    tenant_a, _ = create_tenant("cli-alpha", "CLI Alpha")

    exit_code = migrations_cli_main([])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["control"]["current_version"] == "0005_totp_oidc"
    assert output["tenants"][tenant_a.id]["current_version"] == "0001_initial"


def test_two_tenants_store_identical_ticket_id_without_collision_or_leakage():
    tenant_a, _ = create_tenant("acme-alpha", "Acme Alpha")
    tenant_b, _ = create_tenant("beta-corp", "Beta Corp")

    assert tenant_db_path(tenant_a.id) != tenant_db_path(tenant_b.id)
    assert tenant_db_path(tenant_a.id).exists()
    assert tenant_db_path(tenant_b.id).exists()

    shared_ticket_id = "ticket_shared_100"

    with tenant_context(tenant_a.id):
        ops.save_brief(
            _make_ticket(shared_ticket_id, "alice@alpha.test", "Alpha checkout broken"),
            _make_brief(
                root_cause="known_bug",
                severity="high",
                service="AlphaCheckout",
                confidence=90,
                summary="Alpha failure",
            ),
        )

    with tenant_context(tenant_b.id):
        assert ops.ticket_exists(shared_ticket_id) is False
        assert ops.get_recent_briefs() == []
        assert ops.find_similar("alice@alpha.test") is None
        assert ops.get_stats("affected_service") == {}
        assert ops.get_avg_confidence() == 0.0

        ops.save_brief(
            _make_ticket(shared_ticket_id, "bob@beta.test", "Beta login broken"),
            _make_brief(
                root_cause="service_degradation",
                severity="critical",
                service="BetaAuth",
                confidence=60,
                summary="Beta failure",
            ),
        )

    with tenant_context(tenant_a.id):
        assert ops.ticket_exists(shared_ticket_id) is True
        a_briefs = ops.get_recent_briefs()
        assert len(a_briefs) == 1
        assert a_briefs[0]["customer_email"] == "alice@alpha.test"
        assert a_briefs[0]["affected_service"] == "AlphaCheckout"
        assert ops.find_similar("bob@beta.test") is None
        assert ops.get_stats("affected_service") == {"AlphaCheckout": 1}
        assert ops.get_avg_confidence() == 90.0

    with tenant_context(tenant_b.id):
        assert ops.ticket_exists(shared_ticket_id) is True
        b_briefs = ops.get_recent_briefs()
        assert len(b_briefs) == 1
        assert b_briefs[0]["customer_email"] == "bob@beta.test"
        assert b_briefs[0]["affected_service"] == "BetaAuth"
        assert ops.find_similar("alice@alpha.test") is None
        assert ops.get_stats("affected_service") == {"BetaAuth": 1}
        assert ops.get_avg_confidence() == 60.0


def test_get_session_refuses_missing_unknown_and_path_traversal_context(tmp_path):
    assert get_current_tenant() is None
    with pytest.raises(TenantContextError):
        with get_session():
            pass

    with pytest.raises(TenantNotFoundError):
        with tenant_context("ten_does_not_exist"):
            with get_session():
                pass
    assert not (tmp_path / "mt_tenants" / "ten_does_not_exist").exists()

    for bad_id in ("../escape", "..\\escape", "a/b", "a\\b", ".", "..", "bad\x00id"):
        with pytest.raises(TenantNotFoundError):
            with tenant_context(bad_id):
                with get_session():
                    pass

    # If a registered tenant's DB file is missing on disk, get_session must refuse to create one.
    tenant, _ = create_tenant("missing-file", "Missing File")
    db_file = tenant_db_path(tenant.id)
    db_file.unlink()
    with pytest.raises(TenantNotFoundError):
        with tenant_context(tenant.id):
            with get_session():
                pass
    assert not db_file.exists()


def test_nested_tenant_context_restores_previous_tenant():
    tenant_a, _ = create_tenant("nest-a", "Nest A")
    tenant_b, _ = create_tenant("nest-b", "Nest B")

    assert get_current_tenant() is None
    with tenant_context(tenant_a.id):
        assert get_current_tenant().tenant_id == tenant_a.id
        with tenant_context(tenant_b.id):
            assert get_current_tenant().tenant_id == tenant_b.id
        assert get_current_tenant().tenant_id == tenant_a.id
    assert get_current_tenant() is None


def test_tenant_creation_is_idempotent_and_recovers_missing_db():
    first, mig1 = create_tenant("retry-co", "Retry Co")
    assert mig1.applied == ("0001_initial",)

    with tenant_context(first.id):
        ops.save_brief(
            _make_ticket("t-keep", "keep@retry.test", "Keep me"),
            _make_brief(
                root_cause="known_bug",
                severity="medium",
                service="Core",
                confidence=80,
                summary="Keep",
            ),
        )

    second, mig2 = create_tenant("retry-co", "Retry Co")
    assert second.id == first.id
    assert mig2.applied == ()
    assert mig2.current_version == "0001_initial"

    with tenant_context(first.id):
        assert ops.ticket_exists("t-keep") is True

    # Simulate crash after control DB insert before tenant DB creation.
    db_file = tenant_db_path(first.id)
    db_file.unlink()
    recovered, mig3 = create_tenant("retry-co", "Retry Co")
    assert recovered.id == first.id
    assert db_file.exists()
    assert mig3.applied == ("0001_initial",)


def test_slug_validation_accepts_valid_and_rejects_invalid_and_all_reserved():
    for valid in ("abc", "acme", "acme-corp", "tenant-123", "0123", "a" * 63, "default"):
        assert validate_slug(valid) == valid
        assert is_valid_slug(valid) is True

    invalid_formats = (
        "",
        "a",
        "ab",
        "a" * 64,
        "-acme",
        "acme-",
        "ac--me",
        "Acme",
        "ACME",
        "acme_corp",
        "acme.corp",
        "acme corp",
        "../acme",
    )
    for invalid in invalid_formats:
        assert is_valid_slug(invalid) is False
        with pytest.raises(InvalidTenantSlugError):
            validate_slug(invalid)

    assert set(EXPECTED_RESERVED_SLUGS).issubset(RESERVED_SLUGS)
    for reserved in EXPECTED_RESERVED_SLUGS:
        assert is_valid_slug(reserved) is False
        with pytest.raises(InvalidTenantSlugError, match="reserved"):
            validate_slug(reserved)
        with pytest.raises(InvalidTenantSlugError):
            create_tenant(reserved, "Reserved Attempt")


def test_tenant_status_transitions_and_access_rejection():
    tenant, _ = create_tenant("lifecycle-co", "Lifecycle Co", status="pending")
    assert tenant.status == "pending"

    with tenant_context(tenant.id):
        with get_session() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1

    active = update_tenant_status(tenant.id, "active")
    assert active.status == "active"
    with tenant_context(tenant.id):
        with get_session() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1

    suspended = update_tenant_status(tenant.id, "suspended")
    assert suspended.status == "suspended"
    with pytest.raises(TenantStatusError):
        with tenant_context(tenant.id):
            with get_session():
                pass

    reactivated = update_tenant_status(tenant.id, "active")
    assert reactivated.status == "active"

    deleted = update_tenant_status(tenant.id, "deleted")
    assert deleted.status == "deleted"
    assert deleted.deleted_at is not None
    with pytest.raises(TenantStatusError):
        with tenant_context(tenant.id):
            with get_session():
                pass
    with pytest.raises(TenantStatusError):
        update_tenant_status(tenant.id, "active")


def test_delete_tenant_removes_or_archives_only_target_tenant():
    tenant_a, _ = create_tenant("del-alpha", "Delete Alpha")
    tenant_b, _ = create_tenant("del-beta", "Keep Beta")
    tenant_c, _ = create_tenant("del-gamma", "Purge Gamma")

    for tenant, email in (
        (tenant_a, "a@alpha.test"),
        (tenant_b, "b@beta.test"),
        (tenant_c, "c@gamma.test"),
    ):
        with tenant_context(tenant.id):
            ops.save_brief(
                _make_ticket("t-1", email, "body"),
                _make_brief(
                    root_cause="known_bug",
                    severity="high",
                    service="Payments",
                    confidence=88,
                    summary="summary",
                ),
            )

    dir_a = tenant_dir_path(tenant_a.id)
    dir_b = tenant_dir_path(tenant_b.id)
    dir_c = tenant_dir_path(tenant_c.id)

    archived_info = delete_tenant(tenant_a.id, archive=True)
    assert archived_info["status"] == "deleted"
    assert archived_info["archived"] is True
    assert not dir_a.exists()
    assert Path(archived_info["archived_path"]).exists()
    assert (Path(archived_info["archived_path"]) / "nexus.db").exists()

    record_a = get_tenant_by_id(tenant_a.id)
    assert record_a is not None
    assert record_a.status == "deleted"
    assert record_a.deleted_at is not None

    with pytest.raises(TenantStatusError):
        with tenant_context(tenant_a.id):
            ops.get_recent_briefs()

    purged_info = delete_tenant(tenant_c.id, archive=False)
    assert purged_info["archived"] is False
    assert purged_info["data_removed"] is True
    assert not dir_c.exists()

    # Tenant B must remain completely intact.
    assert dir_b.exists()
    assert tenant_db_path(tenant_b.id).exists()
    with tenant_context(tenant_b.id):
        briefs = ops.get_recent_briefs()
        assert len(briefs) == 1
        assert briefs[0]["customer_email"] == "b@beta.test"


def test_host_middleware_routes_by_subdomain_and_verified_custom_domain_and_resets(
    monkeypatch,
):
    tenant_a, _ = create_tenant("acme", "Acme Inc")
    tenant_b, _ = create_tenant("globex", "Globex Inc")
    set_custom_domain(tenant_a.id, "support.acme.io", verified=True)
    set_custom_domain(tenant_b.id, "unverified.globex.io", verified=False)

    with tenant_context(tenant_a.id):
        ops.save_brief(
            _make_ticket("shared-1", "a@acme.io", "Acme issue"),
            _make_brief(
                root_cause="known_bug",
                severity="high",
                service="AcmeService",
                confidence=95,
                summary="Acme",
            ),
        )
    with tenant_context(tenant_b.id):
        ops.save_brief(
            _make_ticket("shared-1", "b@globex.io", "Globex issue"),
            _make_brief(
                root_cause="known_bug",
                severity="low",
                service="GlobexService",
                confidence=72,
                summary="Globex",
            ),
        )

    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,*.example.com,support.acme.io,unverified.globex.io",
    )
    from auth.passwords import hash_password
    from auth.sessions import create_session, format_utc, utc_now

    now_str = format_utc(utc_now())
    pw_hash = hash_password("StrongTenantPassword!2026")
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', ?, ?, ?)""",
            ("usr_acme_1", tenant_a.id, "owner@acme.io", pw_hash, now_str, now_str, now_str),
        )
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', ?, ?, ?)""",
            ("usr_globex_1", tenant_b.id, "owner@globex.io", pw_hash, now_str, now_str, now_str),
        )
    session_a = create_session(tenant_a.id, "usr_acme_1")
    session_b = create_session(tenant_b.id, "usr_globex_1")

    app = create_app()

    # Unauthenticated multi-tenant request -> 401
    unauth_acme = TestClient(app, base_url="https://acme.example.com:8443")
    assert unauth_acme.get("/history").status_code == 401

    # Subdomain with port stripped -> Tenant A
    acme_client = TestClient(app, base_url="https://acme.example.com:8443")
    acme_client.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    res_a = acme_client.get("/history")
    assert res_a.status_code == 200
    assert len(res_a.json()) == 1
    assert res_a.json()[0]["affected_service"] == "AcmeService"
    assert get_current_tenant() is None

    # Subdomain -> Tenant B
    globex_client = TestClient(app, base_url="https://globex.example.com")
    globex_client.cookies.set(settings.SESSION_COOKIE_NAME, session_b.raw_token)
    res_b = globex_client.get("/history")
    assert res_b.status_code == 200
    assert len(res_b.json()) == 1
    assert res_b.json()[0]["affected_service"] == "GlobexService"
    assert get_current_tenant() is None

    # Verified custom domain -> Tenant A
    custom_client = TestClient(app, base_url="https://support.acme.io:443")
    custom_client.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    res_custom = custom_client.get("/history")
    assert res_custom.status_code == 200
    assert res_custom.json()[0]["affected_service"] == "AcmeService"
    assert get_current_tenant() is None

    # Unverified custom domain -> rejected (404)
    unverified_client = TestClient(app, base_url="https://unverified.globex.io")
    assert unverified_client.get("/history").status_code == 404
    assert get_current_tenant() is None

    # Unknown and reserved subdomains -> rejected (404)
    assert TestClient(app, base_url="https://unknown.example.com").get("/history").status_code == 404
    assert TestClient(app, base_url="https://admin.example.com").get("/history").status_code == 404

    # Suspended tenant -> 404 before routing
    update_tenant_status(tenant_b.id, "suspended")
    assert globex_client.get("/history").status_code == 404
    assert get_current_tenant() is None

    # Deleted tenant -> 404
    delete_tenant(tenant_b.id, archive=True)
    assert globex_client.get("/history").status_code == 404
    assert get_current_tenant() is None


def test_init_db_migrates_control_and_existing_tenants():
    tenant_a, _ = create_tenant("init-alpha", "Init Alpha")
    summary = init_db()
    assert summary["control"].current_version == "0005_totp_oidc"
    assert summary["tenants"][tenant_a.id].current_version == "0001_initial"
    assert control_database_path().exists()


def test_slug_and_tenant_id_reject_trailing_newlines():
    with pytest.raises(InvalidTenantSlugError):
        validate_slug("beta\n")
    with pytest.raises(TenantNotFoundError):
        validate_tenant_id("ten_1234\n")


def test_migration_runner_splits_multiple_statements_on_one_line(tmp_path):
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    (mig_dir / "0001_inline.sql").write_text(
        "CREATE TABLE a(id INTEGER); INSERT INTO a VALUES (1); INSERT INTO a VALUES (2);\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "inline.db"
    result = run_migrations(db_path, mig_dir, target="inline")
    assert result.applied == ("0001_inline",)
    conn = sqlite3.connect(db_path)
    try:
        rows = [r[0] for r in conn.execute("SELECT id FROM a ORDER BY id").fetchall()]
        assert rows == [1, 2]
    finally:
        conn.close()


def test_migrate_all_tenants_does_not_recreate_missing_active_db():
    tenant, _ = create_tenant("missing-db", "Missing DB")
    db_path = tenant_db_path(tenant.id)
    assert db_path.exists()
    db_path.unlink()

    results = migrate_all_tenants()
    assert tenant.id not in results
    assert not db_path.exists()


def test_migrations_cli_refuses_deleted_tenant():
    tenant, _ = create_tenant("cli-deleted", "CLI Deleted")
    delete_tenant(tenant.id, archive=False)
    assert not tenant_db_path(tenant.id).exists()

    with pytest.raises(TenantStatusError):
        migrations_cli_main(["--tenant", tenant.id])
    assert not tenant_db_path(tenant.id).exists()


def test_check_disk_space_enforces_threshold_on_tenant_storage(monkeypatch, tmp_path):
    from collections import namedtuple
    from security import health as readiness

    Usage = namedtuple("Usage", ["total", "used", "free"])
    control_dir = control_database_path().parent.resolve()
    tenant_dir = (tmp_path / "separate_tenants").resolve()
    tenant_dir.mkdir()
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tenant_dir))
    monkeypatch.setattr(settings, "READY_MIN_FREE_BYTES", 100 * 1024 * 1024)

    def fake_disk_usage(path):
        resolved = Path(path).resolve()
        if resolved == tenant_dir:
            return Usage(1000, 999, 1024)
        return Usage(10**12, 0, 10**12)

    monkeypatch.setattr(readiness.shutil, "disk_usage", fake_disk_usage)
    ok, _ = readiness.check_disk_space()
    assert ok is False


def test_legacy_database_migrates_into_empty_default_tenant(monkeypatch, tmp_path):
    from db.models import CREATE_INCIDENTS_TABLE, CREATE_INDEXES

    legacy_db = tmp_path / "legacy_nexus.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute(CREATE_INCIDENTS_TABLE)
    conn.execute(
        """CREATE TABLE ticket_reviews (
            ticket_id TEXT PRIMARY KEY REFERENCES incidents(ticket_id),
            environment TEXT NOT NULL, message_body TEXT NOT NULL,
            received_at TEXT NOT NULL, resolved_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE review_actions (
            request_id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL REFERENCES ticket_reviews(ticket_id),
            action TEXT NOT NULL, content TEXT NOT NULL, destination TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )"""
    )
    for idx in CREATE_INDEXES:
        conn.execute(idx)
    conn.execute(
        """INSERT INTO incidents (ticket_id, customer_email, root_cause, confidence_pct,
           severity, affected_service, brief_json)
           VALUES ('legacy-1', 'old@example.com', 'known_bug', 90, 'high', 'Billing', '{}')"""
    )
    conn.execute(
        """INSERT INTO ticket_reviews (ticket_id, environment, message_body, received_at)
           VALUES ('legacy-1', 'demo', 'Legacy body', '2026-01-01T00:00:00Z')"""
    )
    conn.commit()
    conn.close()

    fresh_control = tmp_path / "fresh_control.db"
    fresh_tenants = tmp_path / "fresh_tenants"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{fresh_control}")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(fresh_tenants))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{legacy_db}")
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)

    init_db()
    default_tenant = get_tenant_by_slug(settings.DEFAULT_TENANT_SLUG)
    assert default_tenant is not None
    with tenant_context(default_tenant.id):
        assert ops.ticket_exists("legacy-1") is True
        briefs = ops.get_recent_briefs()
        assert len(briefs) == 1
        assert briefs[0]["ticket_id"] == "legacy-1"


def test_webhook_in_flight_dedup_is_scoped_per_tenant(monkeypatch, tmp_path):
    import base64
    import hashlib
    import hmac
    import json as json_mod
    import os
    from jobs.queue import get_job_by_ticket
    from tenants.secrets import save_tenant_secret

    master_key_path = tmp_path / "webhook_master.key"
    master_key_path.write_text(
        f"{base64.b64encode(os.urandom(32)).decode('ascii')}\n",
        encoding="utf-8",
    )
    os.chmod(master_key_path, 0o600)
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(master_key_path))
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "example.com,*.example.com")
    monkeypatch.setattr(settings, "DEMO_MODE", False)

    tenant_a, _ = create_tenant("hook-alpha", "Hook Alpha")
    tenant_b, _ = create_tenant("hook-beta", "Hook Beta")
    save_tenant_secret(tenant_a.id, "intercom_webhook", "secret-alpha-1")
    save_tenant_secret(tenant_b.id, "intercom_webhook", "secret-beta-2")

    body_dict = {
        "data": {
            "item": {
                "id": "shared-hook-ticket",
                "user": {"email": "u@example.com"},
                "conversation_message": {"body": "Need help"},
                "created_at": "2026-01-01T00:00:00+00:00",
                "tags": {"tags": []},
            }
        }
    }
    raw_body = json_mod.dumps(body_dict).encode()
    sig_a = "sha256=" + hmac.new(b"secret-alpha-1", raw_body, hashlib.sha256).hexdigest()
    sig_b = "sha256=" + hmac.new(b"secret-beta-2", raw_body, hashlib.sha256).hexdigest()

    app = create_app()
    res_a = TestClient(app, base_url="http://hook-alpha.example.com").post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": sig_a},
    )
    assert res_a.status_code == 200
    assert res_a.json()["status"] == "queued"

    # Retry for Tenant A while queued -> duplicate_ignored
    res_a_retry = TestClient(app, base_url="http://hook-alpha.example.com").post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": sig_a},
    )
    assert res_a_retry.status_code == 200
    assert res_a_retry.json()["status"] == "duplicate_ignored"
    assert res_a_retry.json()["job_id"] == res_a.json()["job_id"]

    # Same ticket_id for Tenant B while Tenant A is queued -> queued!
    res_b = TestClient(app, base_url="http://hook-beta.example.com").post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": sig_b},
    )
    assert res_b.status_code == 200
    assert res_b.json()["status"] == "queued"

    job_a = get_job_by_ticket(tenant_a.id, "shared-hook-ticket")
    job_b = get_job_by_ticket(tenant_b.id, "shared-hook-ticket")
    assert job_a is not None
    assert job_b is not None
    assert job_a.id != job_b.id
    assert job_a.tenant_id == tenant_a.id
    assert job_b.tenant_id == tenant_b.id
