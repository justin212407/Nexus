"""Comprehensive tests for Issue #39: host routing, Caddy TLS allow, dashboard auth,
tenant-scoped SSE, and platform admin console."""

from __future__ import annotations

import asyncio
import datetime
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from admin.auth import create_platform_admin
from api import stream, webhook
from auth.passwords import hash_password
from auth.rate_limit import reset_auth_rate_limits
from auth.sessions import create_session, format_utc, hash_token, utc_now
from config import settings
from db import ops
from db.control import get_control_session
from db.session import get_session, init_db
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from tenants.context import clear_tenant_context, tenant_context
from tenants.service import (
    create_tenant,
    delete_tenant,
    set_custom_domain,
    tenant_db_path,
    tenant_dir_path,
    update_tenant_status,
)


def _make_ticket(ticket_id: str, email: str, body: str) -> TicketContext:
    return TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body=body,
        created_at=datetime.datetime(2026, 2, 10, 12, 0, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=["demo"],
    )


def _make_brief(service: str, summary: str) -> TechnicalBrief:
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=91,
        severity="high",
        affected_service=service,
        affected_users=42,
        summary=summary,
        signals_used=["sentry"],
        causal_chain=["12:00 - alert triggered"],
        engineer_summary=summary,
        draft_customer_response="We are actively resolving this issue.",
        recommended_action="Deploy hotfix.",
        linear_issue_id=None,
    )


def _create_verified_user_and_session(
    tenant_id: str,
    email: str,
    password: str = "StrongTenantPassword!2026",
):
    now_str = format_utc(utc_now())
    user_id = f"usr_{tenant_id[-8:]}_{abs(hash(email)) % 100000}"
    pw_hash = hash_password(password)
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', ?, ?, ?)""",
            (user_id, tenant_id, email, pw_hash, now_str, now_str, now_str),
        )
    return user_id, create_session(tenant_id, user_id)


@pytest.fixture
def mt_env(monkeypatch, tmp_path):
    """Isolated multi-tenant + production-like environment for #39 tests."""
    clear_tenant_context()
    reset_auth_rate_limits()
    stream.subscribers_by_tenant.clear()

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{tmp_path}/mt_control.db")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "mt_tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/mt_legacy.db")
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ADMIN_SUBDOMAIN", "admin")
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,*.example.com,support.alpha.io,unverified.beta.io,127.0.0.1,localhost,testserver",
    )
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    monkeypatch.setattr(settings, "READY_MIN_FREE_BYTES", 1)

    init_db()
    app = create_app()
    yield app

    stream.subscribers_by_tenant.clear()
    reset_auth_rate_limits()
    clear_tenant_context()


def _seed_tenant_ticket(tenant_id: str, ticket_id: str, email: str, service: str):
    with tenant_context(tenant_id):
        ops.save_brief(
            _make_ticket(ticket_id, email, f"Issue for {service}"),
            _make_brief(service, f"Summary for {service}"),
        )


def test_unauthenticated_dashboard_routes_return_401_in_multitenant_and_prod(
    mt_env,
    monkeypatch,
):
    app = mt_env
    tenant_a, _ = create_tenant("alpha", "Alpha Corp")
    _seed_tenant_ticket(tenant_a.id, "t-unauth-1", "c@alpha.test", "AlphaAPI")

    for prod_mode in (False, True):
        monkeypatch.setattr(settings, "PRODUCTION_MODE", prod_mode)
        client = TestClient(app, base_url="https://alpha.example.com")

        assert client.get("/history").status_code == 401
        assert client.get("/stats").status_code == 401
        assert client.get("/tickets/config").status_code == 401
        assert client.get("/stream").status_code == 401
        assert (
            client.post(
                "/tickets/t-unauth-1/resolve",
                json={
                    "request_id": "req-unauth-001",
                    "content": "",
                    "destination": "NEXUS workspace",
                },
                headers={"Origin": "https://alpha.example.com"},
            ).status_code
            == 401
        )


def test_cross_tenant_cookie_reuse_is_rejected_across_all_dashboard_routes(mt_env):
    app = mt_env
    tenant_a, _ = create_tenant("alpha", "Alpha Corp")
    tenant_b, _ = create_tenant("beta", "Beta Corp")
    _seed_tenant_ticket(tenant_a.id, "t-shared", "c@alpha.test", "AlphaService")
    _seed_tenant_ticket(tenant_b.id, "t-shared", "c@beta.test", "BetaService")

    _, session_a = _create_verified_user_and_session(tenant_a.id, "owner@alpha.test")
    _, session_b = _create_verified_user_and_session(tenant_b.id, "owner@beta.test")

    # Tenant A's session works on Tenant A (with CSRF on mutation).
    alpha = TestClient(app, base_url="https://alpha.example.com")
    alpha.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    assert alpha.get("/history").status_code == 200
    assert alpha.get("/history").json()[0]["affected_service"] == "AlphaService"
    assert alpha.get("/stats").status_code == 200
    assert alpha.get("/tickets/config").status_code == 200

    # Mutation without CSRF fails with 403.
    assert (
        alpha.post(
            "/tickets/t-shared/resolve",
            json={
                "request_id": "req-alpha-no-csrf",
                "content": "",
                "destination": "NEXUS workspace",
            },
            headers={"Origin": "https://alpha.example.com"},
        ).status_code
        == 403
    )

    # Mutation with valid CSRF + same-origin succeeds.
    ok_resolve = alpha.post(
        "/tickets/t-shared/resolve",
        json={
            "request_id": "req-alpha-valid-csrf",
            "content": "",
            "destination": "NEXUS workspace",
        },
        headers={
            "Origin": "https://alpha.example.com",
            "X-CSRF-Token": session_a.csrf_token,
        },
    )
    assert ok_resolve.status_code == 200

    # Tenant A's session cookie MUST be rejected (401) on Tenant B across every route.
    beta_with_a = TestClient(app, base_url="https://beta.example.com")
    beta_with_a.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    assert beta_with_a.get("/history").status_code == 401
    assert beta_with_a.get("/stats").status_code == 401
    assert beta_with_a.get("/tickets/config").status_code == 401
    assert beta_with_a.get("/stream").status_code == 401
    assert (
        beta_with_a.post(
            "/tickets/t-shared/resolve",
            json={
                "request_id": "req-cross-tenant-1",
                "content": "",
                "destination": "NEXUS workspace",
            },
            headers={
                "Origin": "https://beta.example.com",
                "X-CSRF-Token": session_a.csrf_token,
            },
        ).status_code
        == 401
    )

    # Tenant B's own session still works cleanly and sees unresolved ticket.
    beta = TestClient(app, base_url="https://beta.example.com")
    beta.cookies.set(settings.SESSION_COOKIE_NAME, session_b.raw_token)
    beta_history = beta.get("/history")
    assert beta_history.status_code == 200
    assert beta_history.json()[0]["affected_service"] == "BetaService"
    assert beta_history.json()[0]["review_resolved_at"] is None


def test_unknown_suspended_deleted_hosts_return_404_without_touching_tenant_db(
    mt_env,
    monkeypatch,
):
    app = mt_env
    tenant_s, _ = create_tenant("suspendme", "Suspend Me")
    tenant_d, _ = create_tenant("deleteme", "Delete Me")
    _, session_s = _create_verified_user_and_session(tenant_s.id, "u@suspendme.test")
    _, session_d = _create_verified_user_and_session(tenant_d.id, "u@deleteme.test")

    update_tenant_status(tenant_s.id, "suspended")
    delete_tenant(tenant_d.id, archive=True)

    # Spy on db.session.get_session to prove tenant SQLite is NEVER opened.
    db_opens: list[str] = []
    real_get_session = get_session

    def spy_get_session():
        db_opens.append("opened")
        return real_get_session()

    monkeypatch.setattr("db.session.get_session", spy_get_session)
    monkeypatch.setattr("db.ops.get_session", spy_get_session)

    for url, cookie in (
        ("https://nonexistent.example.com", None),
        ("https://suspendme.example.com", session_s.raw_token),
        ("https://deleteme.example.com", session_d.raw_token),
        ("https://unverified.beta.io", None),
    ):
        client = TestClient(app, base_url=url)
        if cookie:
            client.cookies.set(settings.SESSION_COOKIE_NAME, cookie)
        for path in ("/history", "/stats", "/tickets/config", "/stream", "/auth/me"):
            assert client.get(path).status_code == 404, f"{url}{path} should return 404"

    assert db_opens == []


def test_host_isolation_between_admin_tenant_and_apex_hosts(mt_env):
    app = mt_env
    tenant_a, _ = create_tenant("alpha", "Alpha Corp")
    _, session_a = _create_verified_user_and_session(tenant_a.id, "owner@alpha.test")

    # /admin/* on non-admin hosts returns 404.
    for url in (
        "https://alpha.example.com",
        "https://example.com",
        "https://www.example.com",
        "https://unknown.example.com",
    ):
        client = TestClient(app, base_url=url)
        assert client.get("/admin/me").status_code == 404
        assert client.get("/admin/tenants").status_code == 404

    # Tenant routes on admin host return 404; /health and /ready still work.
    admin_client = TestClient(app, base_url="https://admin.example.com:8443")
    admin_client.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    for path in ("/history", "/stats", "/stream", "/tickets/config", "/auth/me"):
        assert admin_client.get(path).status_code == 404
    assert admin_client.get("/health").status_code == 200
    assert admin_client.get("/ready").status_code == 200

    # Apex signup and resend routes continue to work cleanly.
    apex = TestClient(app, base_url="https://example.com")
    signup_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Apex New Co",
            "slug": "apexnew",
            "email": "founder@apexnew.test",
            "password": "ApexSignupPassword!2026",
        },
    )
    assert signup_resp.status_code == 201

    www = TestClient(app, base_url="https://www.example.com")
    resend_resp = www.post(
        "/auth/verify-email/resend",
        json={"email": "founder@apexnew.test", "slug": "apexnew"},
    )
    assert resend_resp.status_code == 200


def test_caddy_on_demand_tls_allow_endpoint(mt_env):
    app = mt_env
    active_tenant, _ = create_tenant("activeco", "Active Co", status="active")
    pending_tenant, _ = create_tenant("pendingco", "Pending Co", status="pending")
    suspended_tenant, _ = create_tenant("suspendedco", "Suspended Co", status="active")
    deleted_tenant, _ = create_tenant("deletedco", "Deleted Co", status="active")

    set_custom_domain(active_tenant.id, "support.alpha.io", verified=True)
    set_custom_domain(pending_tenant.id, "pending.custom.io", verified=True)
    set_custom_domain(suspended_tenant.id, "suspended.custom.io", verified=True)
    set_custom_domain(deleted_tenant.id, "deleted.custom.io", verified=True)

    unverified_tenant, _ = create_tenant("unverifiedco", "Unverified Co", status="active")
    set_custom_domain(unverified_tenant.id, "unverified.beta.io", verified=False)

    update_tenant_status(suspended_tenant.id, "suspended")
    delete_tenant(deleted_tenant.id, archive=True)

    caddy = TestClient(app, base_url="http://127.0.0.1")

    allowed_domains = (
        "example.com",
        "www.example.com",
        "admin.example.com",
        "activeco.example.com",
        "pendingco.example.com",
        "support.alpha.io",
        "pending.custom.io",
        "ACTIVECO.EXAMPLE.COM.",
    )
    for domain in allowed_domains:
        resp = caddy.get("/internal/caddy/allow", params={"domain": domain})
        assert resp.status_code == 200, f"Expected 200 for {domain}, got {resp.status_code}"
        assert resp.json()["allowed"] is True

    rejected_domains = (
        "",
        "   ",
        "unknown.example.com",
        "api.example.com",
        "a.b.example.com",
        "suspendedco.example.com",
        "suspended.custom.io",
        "deletedco.example.com",
        "deleted.custom.io",
        "unverified.beta.io",
        "evil.otherdomain.test",
        "bad domain.example.com",
    )
    for domain in rejected_domains:
        resp = caddy.get("/internal/caddy/allow", params={"domain": domain})
        assert resp.status_code == 404, f"Expected 404 for {domain!r}, got {resp.status_code}"

    # Missing query parameter also returns 404.
    assert caddy.get("/internal/caddy/allow").status_code == 404


@pytest.mark.asyncio
async def test_sse_isolation_between_tenants_and_missing_context_drops(mt_env, monkeypatch):
    tenant_a, _ = create_tenant("ssealpha", "SSE Alpha")
    tenant_b, _ = create_tenant("ssebeta", "SSE Beta")

    gen_a = stream.event_generator(tenant_id=tenant_a.id)
    gen_b = stream.event_generator(tenant_id=tenant_b.id)
    assert await gen_a.__anext__() == ": connected\n\n"
    assert await gen_b.__anext__() == ": connected\n\n"

    # Broadcast with no tenant context and no tenant_id drops without writing to any queue.
    clear_tenant_context()
    dropped = await stream.broadcast({"event": "started", "ticket_id": "orphan-1"})
    assert dropped == 0
    for q in stream.subscribers_by_tenant[tenant_a.id]:
        assert q.empty()
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    # Broadcast to Tenant A reaches ONLY Tenant A and includes tenant_id.
    delivered_a = await stream.broadcast(
        {"event": "started", "ticket_id": "t-a-1"},
        tenant_id=tenant_a.id,
    )
    assert delivered_a == 1
    msg_a = await asyncio.wait_for(gen_a.__anext__(), timeout=1)
    payload_a = json.loads(msg_a.removeprefix("data: ").strip())
    assert payload_a["ticket_id"] == "t-a-1"
    assert payload_a["tenant_id"] == tenant_a.id
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    # Broadcast to Tenant B reaches ONLY Tenant B and includes tenant_id.
    delivered_b = await stream.broadcast(
        {"event": "completed", "ticket_id": "t-b-1"},
        tenant_id=tenant_b.id,
    )
    assert delivered_b == 1
    msg_b = await asyncio.wait_for(gen_b.__anext__(), timeout=1)
    payload_b = json.loads(msg_b.removeprefix("data: ").strip())
    assert payload_b["ticket_id"] == "t-b-1"
    assert payload_b["tenant_id"] == tenant_b.id
    for q in stream.subscribers_by_tenant[tenant_a.id]:
        assert q.empty()

    # End-to-end webhook.run_pipeline emits lifecycle events ONLY to its tenant.
    brief_a = _make_brief("AlphaPipe", "Alpha pipe summary")

    async def fake_ainvoke(payload):
        return {
            "result_set": [{"id": "r1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": brief_a,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))
    await webhook.run_pipeline(
        _make_ticket("pipe-a-1", "a@ssealpha.test", "broken"),
        tenant_id=tenant_a.id,
    )

    seen_events = []
    for _ in range(6):
        raw = await asyncio.wait_for(gen_a.__anext__(), timeout=1)
        parsed = json.loads(raw.removeprefix("data: ").strip())
        assert parsed["tenant_id"] == tenant_a.id
        seen_events.append(parsed["event"])
    assert seen_events == [
        "started",
        "sources_checked",
        "coral_done",
        "signal_done",
        "synthesis_done",
        "completed",
    ]
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    # Pipeline failure emits error event ONLY to its tenant (still inside tenant context).
    async def failing_ainvoke(payload):
        raise RuntimeError("boom-tenant-a")

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=failing_ainvoke))
    await webhook.run_pipeline(
        _make_ticket("pipe-a-err", "a@ssealpha.test", "broken"),
        tenant_id=tenant_a.id,
    )
    err_events = []
    for _ in range(3):
        raw = await asyncio.wait_for(gen_a.__anext__(), timeout=1)
        parsed = json.loads(raw.removeprefix("data: ").strip())
        assert parsed["tenant_id"] == tenant_a.id
        err_events.append(parsed["event"])
    assert err_events == ["started", "sources_checked", "error"]
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    await gen_a.aclose()
    await gen_b.aclose()
    assert stream.subscribers_by_tenant == {}


@pytest.mark.asyncio
async def test_http_sse_stream_endpoint_enforces_auth_and_tenant_scoping(mt_env):
    app = mt_env
    tenant_a, _ = create_tenant("httpa", "HTTP Alpha")
    tenant_b, _ = create_tenant("httpb", "HTTP Beta")
    _, session_a = _create_verified_user_and_session(tenant_a.id, "owner@httpa.test")

    received_chunks: asyncio.Queue = asyncio.Queue()
    disconnect_event = asyncio.Event()
    response_meta: dict = {}

    async def receive():
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            response_meta["status"] = message["status"]
            response_meta["headers"] = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                await received_chunks.put(body.decode("utf-8"))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": "/stream",
        "raw_path": b"/stream",
        "query_string": b"",
        "headers": [
            (b"host", b"httpa.example.com"),
            (
                b"cookie",
                f"{settings.SESSION_COOKIE_NAME}={session_a.raw_token}".encode("latin-1"),
            ),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("httpa.example.com", 443),
    }

    task = asyncio.create_task(app(scope, receive, send))
    try:
        first_chunk = await asyncio.wait_for(received_chunks.get(), timeout=2)
        assert response_meta["status"] == 200
        assert "text/event-stream" in response_meta["headers"]["content-type"]
        assert first_chunk == ": connected\n\n"

        # Broadcast to Tenant B first (must NOT arrive on Tenant A's stream),
        # then broadcast to Tenant A (MUST arrive).
        await stream.broadcast(
            {"event": "started", "ticket_id": "secret-b"},
            tenant_id=tenant_b.id,
        )
        await stream.broadcast(
            {"event": "started", "ticket_id": "visible-a"},
            tenant_id=tenant_a.id,
        )

        event_chunk = await asyncio.wait_for(received_chunks.get(), timeout=2)
        parsed = json.loads(event_chunk.removeprefix("data: ").strip())
        assert parsed["ticket_id"] == "visible-a"
        assert parsed["tenant_id"] == tenant_a.id
    finally:
        disconnect_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert tenant_a.id not in stream.subscribers_by_tenant


def test_local_single_tenant_mode_allows_admin_and_validates_present_cookies(
    monkeypatch,
    tmp_path,
):
    clear_tenant_context()
    reset_auth_rate_limits()
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{tmp_path}/local_control.db")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "local_tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/local_legacy.db")
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
    init_db()

    create_platform_admin("localadmin@nexus.test", "LocalAdminPassword!2026")
    app = create_app()

    # Local unauthenticated dashboard access still works for demo/dev.
    local = TestClient(app, base_url="https://localhost")
    assert local.get("/history").status_code == 200
    assert local.get("/stats").status_code == 200
    assert local.get("/tickets/config").status_code == 200

    # If a session cookie IS provided locally, it must still be validated strictly.
    bad_cookie_client = TestClient(app, base_url="https://localhost")
    bad_cookie_client.cookies.set(settings.SESSION_COOKIE_NAME, "forged-session-token")
    assert bad_cookie_client.get("/history").status_code == 401

    # /admin/* is reachable on localhost in local dev/test mode.
    login_resp = local.post(
        "/admin/login",
        json={"email": "localadmin@nexus.test", "password": "LocalAdminPassword!2026"},
    )
    assert login_resp.status_code == 200
    assert local.get("/admin/me").status_code == 200
    assert local.get("/admin/tenants").status_code == 200


def test_platform_admin_console_auth_lifecycle_and_audit_trail(mt_env):
    app = mt_env
    admin_password = "PlatformAdminPassword!2026"
    admin_record = create_platform_admin("ops@nexus.test", admin_password)
    disabled_admin = create_platform_admin(
        "disabled@nexus.test",
        "DisabledAdminPassword!2026",
        status="disabled",
    )
    assert disabled_admin.status == "disabled"

    # Seed two tenants with data, users, sessions, and a secret row in control DB.
    tenant_a, _ = create_tenant("acme", "Acme Corp")
    tenant_b, _ = create_tenant("globex", "Globex Inc")
    set_custom_domain(tenant_a.id, "support.alpha.io", verified=True)

    _seed_tenant_ticket(tenant_a.id, "acme-t1", "alice@acme.test", "AcmeBilling")
    _seed_tenant_ticket(tenant_b.id, "globex-t1", "bob@globex.test", "GlobexAuth")

    _, session_a = _create_verified_user_and_session(tenant_a.id, "owner@acme.test")
    _, session_b = _create_verified_user_and_session(tenant_b.id, "owner@globex.test")

    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO tenant_secrets (id, tenant_id, provider, ciphertext, key_version)
               VALUES ('sec_1', ?, 'intercom', 'SUPER_SECRET_CIPHERTEXT_ACME', 1)""",
            (tenant_a.id,),
        )

    admin_client = TestClient(app, base_url="https://admin.example.com")

    # 1. Unauthenticated / regular tenant user cannot access /admin/*.
    assert admin_client.get("/admin/me").status_code == 401
    assert admin_client.get("/admin/tenants").status_code == 401

    tenant_cookie_on_admin = TestClient(app, base_url="https://admin.example.com")
    tenant_cookie_on_admin.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    assert tenant_cookie_on_admin.get("/admin/me").status_code == 401
    assert tenant_cookie_on_admin.get("/admin/tenants").status_code == 401

    # Even stuffing a tenant session token into the admin cookie name fails.
    stuffed_cookie = TestClient(app, base_url="https://admin.example.com")
    stuffed_cookie.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, session_a.raw_token)
    assert stuffed_cookie.get("/admin/me").status_code == 401

    # 2. Failed admin login & disabled admin login return 401 and audit failure.
    bad_login = admin_client.post(
        "/admin/login",
        json={"email": "ops@nexus.test", "password": "WrongAdminPassword!2026"},
    )
    assert bad_login.status_code == 401
    assert (
        admin_client.post(
            "/admin/login",
            json={"email": "disabled@nexus.test", "password": "DisabledAdminPassword!2026"},
        ).status_code
        == 401
    )

    # 3. Valid admin login issues strictly host-only __Secure- cookie and hashes token.
    login_resp = admin_client.post(
        "/admin/login",
        json={"email": "OPS@nexus.test", "password": admin_password},
    )
    assert login_resp.status_code == 200
    login_body = login_resp.json()
    admin_csrf = login_body["csrf_token"]
    assert login_body["admin"]["id"] == admin_record.id
    assert login_body["admin"]["email"] == "ops@nexus.test"

    set_cookie_headers = login_resp.headers.get_list("set-cookie")
    assert len(set_cookie_headers) == 1
    cookie_header = set_cookie_headers[0]
    assert cookie_header.startswith("__Secure-nexus_admin_session=")
    assert "domain=" not in cookie_header.lower()
    assert "httponly" in cookie_header.lower()
    assert "; secure" in cookie_header.lower()
    assert "samesite=lax" in cookie_header.lower()

    raw_admin_cookie = login_resp.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)
    assert raw_admin_cookie
    with get_control_session() as conn:
        ases_row = conn.execute(
            "SELECT token_hash FROM admin_sessions WHERE admin_id = ?",
            (admin_record.id,),
        ).fetchone()
    assert ases_row is not None
    assert ases_row["token_hash"] == hash_token(raw_admin_cookie)
    assert ases_row["token_hash"] != raw_admin_cookie

    # Admin cookie on a tenant host trying /admin/* gets 404.
    admin_on_tenant = TestClient(app, base_url="https://acme.example.com")
    admin_on_tenant.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, raw_admin_cookie)
    assert admin_on_tenant.get("/admin/tenants").status_code == 404

    # 4. GET /admin/me and GET /admin/tenants.
    me_resp = admin_client.get("/admin/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == admin_record.id

    list_resp = admin_client.get("/admin/tenants")
    assert list_resp.status_code == 200
    tenants_by_slug = {t["slug"]: t for t in list_resp.json()["tenants"]}
    assert set(tenants_by_slug) == {"acme", "globex"}
    assert tenants_by_slug["acme"]["status"] == "active"
    assert tenants_by_slug["acme"]["custom_domain"] == "support.alpha.io"
    assert tenants_by_slug["acme"]["created_at"]
    assert "SUPER_SECRET_CIPHERTEXT_ACME" not in list_resp.text

    # 5. CSRF is enforced on mutating admin routes.
    assert (
        admin_client.post(
            f"/admin/tenants/{tenant_a.id}/suspend",
            headers={"Origin": "https://admin.example.com"},
        ).status_code
        == 403
    )
    assert (
        admin_client.post(
            f"/admin/tenants/{tenant_a.id}/suspend",
            headers={
                "Origin": "https://evil.example",
                "X-CSRF-Token": admin_csrf,
            },
        ).status_code
        == 403
    )

    admin_headers = {
        "Origin": "https://admin.example.com",
        "X-CSRF-Token": admin_csrf,
    }

    # 6. Suspend Tenant A: suspends status, revokes ONLY Tenant A sessions, audits action.
    suspend_resp = admin_client.post(
        f"/admin/tenants/{tenant_a.id}/suspend",
        headers=admin_headers,
    )
    assert suspend_resp.status_code == 200
    assert suspend_resp.json()["tenant"]["status"] == "suspended"
    assert suspend_resp.json()["revoked_sessions"] == 1

    # Tenant A host now returns 404 and its session is revoked in control DB.
    acme_client = TestClient(app, base_url="https://acme.example.com")
    acme_client.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
    assert acme_client.get("/history").status_code == 404

    # Tenant B remains unaffected.
    globex_client = TestClient(app, base_url="https://globex.example.com")
    globex_client.cookies.set(settings.SESSION_COOKIE_NAME, session_b.raw_token)
    assert globex_client.get("/history").status_code == 200

    # 7. Export Tenant A (even while suspended): contains ONLY Tenant A data, zero secrets/passwords.
    export_resp = admin_client.get(f"/admin/tenants/{tenant_a.id}/export")
    assert export_resp.status_code == 200
    export_data = export_resp.json()
    assert export_data["tenant"]["id"] == tenant_a.id
    assert export_data["tenant"]["slug"] == "acme"
    assert len(export_data["incidents"]) == 1
    assert export_data["incidents"][0]["ticket_id"] == "acme-t1"
    assert len(export_data["ticket_reviews"]) == 1
    export_text = json.dumps(export_data)
    assert "globex-t1" not in export_text
    assert "GlobexAuth" not in export_text
    assert "SUPER_SECRET_CIPHERTEXT_ACME" not in export_text
    assert "$argon2id$" not in export_text

    # 8. Activate Tenant A: status returns to active, previously revoked session stays revoked!
    activate_resp = admin_client.post(
        f"/admin/tenants/{tenant_a.id}/activate",
        headers=admin_headers,
    )
    assert activate_resp.status_code == 200
    assert activate_resp.json()["tenant"]["status"] == "active"
    assert acme_client.get("/history").status_code == 401

    # Fresh session on reactivated Tenant A works.
    _, fresh_session_a = _create_verified_user_and_session(tenant_a.id, "member@acme.test")
    acme_client.cookies.set(settings.SESSION_COOKIE_NAME, fresh_session_a.raw_token)
    assert acme_client.get("/history").status_code == 200

    # 9. Delete Tenant A: revokes sessions, archives ONLY Tenant A dir, leaves Tenant B intact.
    dir_a = tenant_dir_path(tenant_a.id)
    dir_b = tenant_dir_path(tenant_b.id)
    assert dir_a.exists()
    assert dir_b.exists()

    delete_resp = admin_client.delete(
        f"/admin/tenants/{tenant_a.id}",
        headers=admin_headers,
    )
    assert delete_resp.status_code == 200
    delete_body = delete_resp.json()
    assert delete_body["status"] == "deleted"
    assert delete_body["archived"] is True
    assert delete_body["data_removed"] is True
    assert delete_body["revoked_sessions"] == 1
    assert not dir_a.exists()
    assert dir_b.exists()
    assert tenant_db_path(tenant_b.id).exists()
    assert acme_client.get("/history").status_code == 404
    assert globex_client.get("/history").status_code == 200

    # Cannot reactivate a deleted tenant (409).
    assert (
        admin_client.post(
            f"/admin/tenants/{tenant_a.id}/activate",
            headers=admin_headers,
        ).status_code
        == 409
    )

    # 10. Admin logout revokes admin session and clears cookie.
    logout_resp = admin_client.post("/admin/logout", headers=admin_headers)
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"status": "logged_out"}

    replay_admin = TestClient(app, base_url="https://admin.example.com")
    replay_admin.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, raw_admin_cookie)
    assert replay_admin.get("/admin/me").status_code == 401

    # 11. Verify complete audit_log trail for every admin action, with zero secret leakage.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, actor_type, actor_id, tenant_id, detail_json FROM audit_log ORDER BY created_at ASC"
        ).fetchall()

    actions = [row["action"] for row in audit_rows]
    for expected_action in (
        "admin.login_failed",
        "admin.login",
        "admin.tenant_suspended",
        "admin.tenant_exported",
        "admin.tenant_activated",
        "admin.tenant_deleted",
        "admin.logout",
    ):
        assert expected_action in actions, f"Missing audit event {expected_action}"

    audit_blob = " ".join(row["detail_json"] for row in audit_rows)
    for secret in (admin_password, raw_admin_cookie, admin_csrf, "SUPER_SECRET_CIPHERTEXT_ACME"):
        assert secret not in audit_blob
