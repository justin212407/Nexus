"""Tests for public tenant branding config and custom domain TXT verification API."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from api import tenant as tenant_api
from auth.passwords import hash_password
from auth.rate_limit import reset_auth_rate_limits
from auth.sessions import create_session, format_utc, utc_now
from config import settings
from db.control import get_control_session
from db.session import init_db
from main import create_app
from tenants.context import clear_tenant_context
from tenants.service import create_tenant


def _create_user_session(tenant_id: str, email: str):
    now_str = format_utc(utc_now())
    user_id = f"usr_{tenant_id[-8:]}_{abs(hash(email)) % 100000}"
    pw_hash = hash_password("StrongTenantPassword!2026")
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', ?, ?, ?)""",
            (user_id, tenant_id, email, pw_hash, now_str, now_str, now_str),
        )
    return user_id, create_session(tenant_id, user_id)


@pytest.fixture
def tenant_env(monkeypatch, tmp_path):
    clear_tenant_context()
    reset_auth_rate_limits()
    monkeypatch.setattr(tenant_api, "dns_txt_resolver", None)

    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/tenant_cfg_control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "tenant_cfg_data"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ADMIN_SUBDOMAIN", "admin")
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,*.example.com,support.acme.io,help.beta.io,127.0.0.1,localhost,testserver",
    )
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", False)
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", True)
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "site_key_public_123")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "SUPER_SECRET_TURNSTILE_KEY")
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)

    init_db()
    app = create_app()
    yield app

    monkeypatch.setattr(tenant_api, "dns_txt_resolver", None)
    reset_auth_rate_limits()
    clear_tenant_context()


def test_public_config_across_apex_tenant_admin_and_local_hosts(
    tenant_env,
    monkeypatch,
    tmp_path,
):
    app = tenant_env
    acme, _ = create_tenant(
        "acme",
        "Acme Support",
        settings_dict={"sentry_org": "acme-internal", "llm_model": "claude-sonnet"},
    )
    _create_user_session(acme.id, "owner@acme.test")

    # 1. Apex host
    apex = TestClient(app, base_url="https://example.com")
    apex_resp = apex.get("/tenant/config")
    assert apex_resp.status_code == 200
    apex_data = apex_resp.json()
    assert apex_data["host_role"] == "apex"
    assert apex_data["multi_tenant"] is True
    assert apex_data["production_mode"] is False
    assert apex_data["demo_mode"] is False
    assert apex_data["signup_enabled"] is True
    assert apex_data["turnstile_site_key"] == "site_key_public_123"
    assert apex_data["base_domain"] == "example.com"
    assert apex_data["tenant"] is None
    assert "SUPER_SECRET_TURNSTILE_KEY" not in apex_resp.text

    www = TestClient(app, base_url="https://www.example.com")
    assert www.get("/tenant/config").json()["host_role"] == "apex"

    # 2. Tenant host (unauthenticated)
    tenant_client = TestClient(app, base_url="https://acme.example.com")
    tenant_resp = tenant_client.get("/tenant/config")
    assert tenant_resp.status_code == 200
    tenant_data = tenant_resp.json()
    assert tenant_data["host_role"] == "tenant"
    assert tenant_data["multi_tenant"] is True
    assert tenant_data["tenant"] == {
        "id": acme.id,
        "slug": "acme",
        "display_name": "Acme Support",
        "status": "active",
        "custom_domain": None,
        "custom_domain_verified": False,
    }
    # Never expose internal settings, secrets, DB paths, or user emails
    assert "SUPER_SECRET_TURNSTILE_KEY" not in tenant_resp.text
    assert "owner@acme.test" not in tenant_resp.text
    assert "acme-internal" not in tenant_resp.text
    assert "nexus.db" not in tenant_resp.text

    # 3. Admin host via /admin/config (respects admin host isolation middleware)
    admin_client = TestClient(app, base_url="https://admin.example.com")
    admin_resp = admin_client.get("/admin/config")
    assert admin_resp.status_code == 200
    admin_data = admin_resp.json()
    assert admin_data["host_role"] == "admin"
    assert admin_data["multi_tenant"] is True
    assert admin_data["tenant"] is None
    assert "SUPER_SECRET_TURNSTILE_KEY" not in admin_resp.text

    # 4. Local single-tenant mode
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/local_cfg_control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "local_cfg_data"))
    init_db()
    local_app = create_app()
    local_client = TestClient(local_app, base_url="https://localhost")
    local_resp = local_client.get("/tenant/config")
    assert local_resp.status_code == 200
    local_data = local_resp.json()
    assert local_data["host_role"] == "local"
    assert local_data["multi_tenant"] is False
    assert local_data["demo_mode"] is True
    assert local_data["tenant"]["slug"] == settings.DEFAULT_TENANT_SLUG


def test_custom_domain_auth_validation_txt_verification_and_audit(
    tenant_env,
    monkeypatch,
):
    app = tenant_env
    acme, _ = create_tenant(
        "acme",
        "Acme Support",
        settings_dict={"sentry_org": "acme-org"},
    )
    beta, _ = create_tenant("beta", "Beta Inc")

    _, session_a = _create_user_session(acme.id, "owner@acme.test")
    _, session_b = _create_user_session(beta.id, "owner@beta.test")

    # Unauthenticated calls are rejected
    anon = TestClient(app, base_url="https://acme.example.com")
    assert anon.get("/tenant/custom-domain").status_code == 401
    assert (
        anon.put(
            "/tenant/custom-domain",
            json={"custom_domain": "support.acme.io"},
            headers={"Origin": "https://acme.example.com"},
        ).status_code
        == 401
    )

    acme_client = TestClient(app, base_url="https://acme.example.com")
    acme_client.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    csrf_headers = {
        "Origin": "https://acme.example.com",
        "X-CSRF-Token": session_a.csrf_token,
    }

    # Initial state has no custom domain
    initial = acme_client.get("/tenant/custom-domain")
    assert initial.status_code == 200
    assert initial.json()["custom_domain"] is None
    assert initial.json()["custom_domain_verified"] is False
    assert initial.json()["instructions"] is None

    # Verify with no domain configured fails cleanly
    assert (
        acme_client.post("/tenant/custom-domain/verify", headers=csrf_headers).status_code
        == 400
    )

    # Missing CSRF rejected on mutation
    assert (
        acme_client.put(
            "/tenant/custom-domain",
            json={"custom_domain": "support.acme.io"},
            headers={"Origin": "https://acme.example.com"},
        ).status_code
        == 403
    )

    # Invalid domains rejected
    invalid_domains = [
        "127.0.0.1",
        "10.0.0.1",
        "::1",
        "*.acme.io",
        "example.com",
        "sub.example.com",
        "localhost",
        "foo.localhost",
        "singlelabel",
        "-leading-hyphen.io",
        "trailing-hyphen-.io",
        "a..b.io",
        "https://support.acme.io",
        "support.acme.io/path",
        "support.acme.io:8443",
        "support.123",
    ]
    for bad in invalid_domains:
        resp = acme_client.put(
            "/tenant/custom-domain",
            json={"custom_domain": bad},
            headers=csrf_headers,
        )
        assert resp.status_code == 400, f"Expected 400 for {bad!r}, got {resp.status_code}"

    # Configure valid domain
    put_resp = acme_client.put(
        "/tenant/custom-domain",
        json={"custom_domain": "Support.Acme.IO"},
        headers=csrf_headers,
    )
    assert put_resp.status_code == 200, put_resp.text
    put_data = put_resp.json()
    assert put_data["status"] == "pending_verification"
    assert put_data["custom_domain"] == "support.acme.io"
    assert put_data["custom_domain_verified"] is False
    assert put_data["txt_record_name"] == "_nexus-verify.support.acme.io"
    txt_token = put_data["txt_record_value"]
    assert txt_token.startswith("nexus-verify=")
    assert put_data["cname_target"] == "example.com"
    assert put_data["instructions"]["txt"]["host"] == "_nexus-verify.support.acme.io"
    assert put_data["instructions"]["txt"]["value"] == txt_token
    assert put_data["instructions"]["cname"]["target"] == "example.com"

    # Existing provider settings in settings_json were preserved
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT settings_json FROM tenants WHERE id = ?",
            (acme.id,),
        ).fetchone()
    stored_settings = json.loads(row["settings_json"])
    assert stored_settings["sentry_org"] == "acme-org"
    assert stored_settings["custom_domain_txt_token"] == txt_token

    # Another tenant cannot claim the same domain
    beta_client = TestClient(app, base_url="https://beta.example.com")
    beta_client.cookies.set(settings.SESSION_COOKIE_NAME, session_b.raw_token)
    conflict_resp = beta_client.put(
        "/tenant/custom-domain",
        json={"custom_domain": "support.acme.io"},
        headers={
            "Origin": "https://beta.example.com",
            "X-CSRF-Token": session_b.csrf_token,
        },
    )
    assert conflict_resp.status_code == 409

    # Verification fails closed on mismatch
    seen_queries: list[str] = []

    def mismatch_resolver(name: str) -> list[str]:
        seen_queries.append(name)
        return ["nexus-verify=wrong-token"]

    monkeypatch.setattr(tenant_api, "dns_txt_resolver", mismatch_resolver)
    fail_resp = acme_client.post("/tenant/custom-domain/verify", headers=csrf_headers)
    assert fail_resp.status_code == 400
    assert seen_queries == ["_nexus-verify.support.acme.io"]
    assert acme_client.get("/tenant/custom-domain").json()["custom_domain_verified"] is False

    # Verification fails closed on DNS exception
    async def error_resolver(name: str) -> list[str]:
        raise tenant_api.DnsLookupError("upstream DNS timeout")

    monkeypatch.setattr(tenant_api, "dns_txt_resolver", error_resolver)
    err_resp = acme_client.post("/tenant/custom-domain/verify", headers=csrf_headers)
    assert err_resp.status_code == 400
    assert acme_client.get("/tenant/custom-domain").json()["custom_domain_verified"] is False

    # Verification succeeds when matching TXT record is present (even wrapped in DNS quotes)
    async def matching_resolver(name: str) -> list[str]:
        assert name == "_nexus-verify.support.acme.io"
        return [f'"{txt_token}"']

    monkeypatch.setattr(tenant_api, "dns_txt_resolver", matching_resolver)
    ok_resp = acme_client.post("/tenant/custom-domain/verify", headers=csrf_headers)
    assert ok_resp.status_code == 200, ok_resp.text
    ok_data = ok_resp.json()
    assert ok_data["verified"] is True
    assert ok_data["custom_domain_verified"] is True
    assert ok_data["status"] == "verified"

    # Verified custom domain now resolves in /tenant/config and /internal/caddy/allow
    custom_host_client = TestClient(app, base_url="https://support.acme.io")
    cfg = custom_host_client.get("/tenant/config")
    assert cfg.status_code == 200
    assert cfg.json()["host_role"] == "tenant"
    assert cfg.json()["tenant"]["id"] == acme.id
    assert cfg.json()["tenant"]["custom_domain"] == "support.acme.io"
    assert cfg.json()["tenant"]["custom_domain_verified"] is True

    caddy = TestClient(app, base_url="http://127.0.0.1")
    assert caddy.get("/internal/caddy/allow", params={"domain": "support.acme.io"}).status_code == 200

    # Delete custom domain clears DB state and TXT token
    del_resp = acme_client.delete("/tenant/custom-domain", headers=csrf_headers)
    assert del_resp.status_code == 200
    assert del_resp.json() == {
        "status": "removed",
        "custom_domain": None,
        "custom_domain_verified": False,
    }
    assert acme_client.get("/tenant/custom-domain").json()["custom_domain"] is None

    with get_control_session() as conn:
        row = conn.execute(
            "SELECT settings_json FROM tenants WHERE id = ?",
            (acme.id,),
        ).fetchone()
        audits = conn.execute(
            """SELECT action, detail_json
               FROM audit_log
               WHERE tenant_id = ?
               ORDER BY created_at ASC, rowid ASC""",
            (acme.id,),
        ).fetchall()

    post_settings = json.loads(row["settings_json"])
    assert "custom_domain_txt_token" not in post_settings
    assert post_settings["sentry_org"] == "acme-org"

    actions = [a["action"] for a in audits]
    assert "tenant.custom_domain_configured" in actions
    assert "tenant.custom_domain_verified" in actions
    assert "tenant.custom_domain_removed" in actions
