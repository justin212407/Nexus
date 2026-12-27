"""End-to-end tests for Single-Host Workspace Mode (SINGLE_HOST_MODE=True)."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from admin.auth import create_platform_admin
from auth import email as auth_email
from auth import turnstile as auth_turnstile
from auth.rate_limit import auth_rate_limiter
from auth.totp import generate_totp_code
from config import settings
from db import ops as db_ops
from db.control import init_control_db
from jobs.queue import get_job_by_ticket
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from tenants.context import tenant_context
from tenants.secrets import save_tenant_secret
from tenants.service import (
    create_tenant,
    delete_tenant,
    get_tenant_by_slug,
    update_tenant_status,
)

SINGLE_HOST = "nexus.vercel.app"
SINGLE_HOST_URL = f"https://{SINGLE_HOST}"


def _extract_token_from_text(text: str) -> str:
    match = re.search(r"https?://\S+", text)
    assert match is not None, f"No URL found in email text: {text}"
    parsed = urlparse(match.group(0))
    tokens = parse_qs(parsed.query).get("token")
    assert tokens and tokens[0], f"No token query parameter in URL: {match.group(0)}"
    return tokens[0]


def _extract_url_from_text(text: str) -> str:
    match = re.search(r"https?://\S+", text)
    assert match is not None, f"No URL found in email text: {text}"
    return match.group(0)


def _sign_body(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _intercom_payload(ticket_id: str, email: str, body: str) -> bytes:
    return json.dumps(
        {
            "topic": "conversation.user.created",
            "data": {
                "item": {
                    "id": ticket_id,
                    "user": {"email": email},
                    "conversation_message": {"body": body},
                    "created_at": datetime.datetime.now(
                        datetime.timezone.utc
                    ).isoformat(),
                    "priority": "urgent",
                    "tags": {"tags": [{"name": "checkout"}]},
                }
            },
        }
    ).encode("utf-8")


def _sample_brief(summary: str, service: str) -> TechnicalBrief:
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=92,
        severity="high",
        affected_service=service,
        affected_users=14,
        summary=summary,
        signals_used=["sentry", "github"],
        causal_chain=["14:18 - deploy pushed", "14:20 - 500 error spike in Sentry"],
        engineer_summary=f"{summary} affecting {service}.",
        draft_customer_response="We have identified the issue and deployed a fix.",
        recommended_action="Send customer response",
    )


@pytest.fixture
def single_host_env(tmp_path, monkeypatch):
    """Configure PRODUCTION_MODE + SINGLE_HOST_MODE on a single Vercel-style host."""
    auth_rate_limiter.reset()
    auth_email.clear_outbox()

    sent_emails: list[dict] = []

    def _capture_resend(request: httpx.Request) -> httpx.Response:
        sent_emails.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"id": "email_test_ok"})

    def _approve_turnstile(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True})

    monkeypatch.setattr(
        auth_email,
        "_http_transport",
        httpx.MockTransport(_capture_resend),
    )
    monkeypatch.setattr(
        auth_turnstile,
        "_http_transport",
        httpx.MockTransport(_approve_turnstile),
    )

    master_key_hex = os.urandom(32).hex()
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "SINGLE_HOST_MODE", True)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", SINGLE_HOST)
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", SINGLE_HOST_URL)
    monkeypatch.setattr(settings, "APP_PUBLIC_SCHEME", "https")
    monkeypatch.setattr(settings, "DEMO_MODE", False)
    monkeypatch.setattr(settings, "LOCAL_DEV_BYPASS", False)
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", True)
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", True)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "ts_secret_test_123")
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "ts_site_test_123")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key_123456")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@nexus.test")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", master_key_hex)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", False)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/control.db",
    )
    monkeypatch.setattr(
        settings,
        "TENANTS_DATA_DIR",
        str(tmp_path / "tenants"),
    )

    init_control_db()
    app = create_app()
    yield app, sent_emails
    auth_rate_limiter.reset()
    auth_email.clear_outbox()


def _signup_and_verify(
    app,
    sent_emails: list[dict],
    *,
    display_name: str,
    slug: str,
    email: str,
    password: str,
) -> tuple[dict, dict]:
    client = TestClient(app, base_url=SINGLE_HOST_URL)
    before_count = len(sent_emails)
    signup_resp = client.post(
        "/auth/signup",
        json={
            "display_name": display_name,
            "slug": slug,
            "email": email,
            "password": password,
            "turnstile_token": "valid-turnstile-token",
        },
    )
    assert signup_resp.status_code == 201, signup_resp.text
    signup_body = signup_resp.json()
    assert signup_body["workspace_url"] == SINGLE_HOST_URL
    assert len(sent_emails) == before_count + 1

    email_text = sent_emails[-1]["text"]
    verify_url = _extract_url_from_text(email_text)
    assert verify_url.startswith(f"{SINGLE_HOST_URL}/verify-email?token=")
    token = _extract_token_from_text(email_text)

    verify_resp = client.post("/auth/verify-email", json={"token": token})
    assert verify_resp.status_code == 200, verify_resp.text
    verify_body = verify_resp.json()
    assert verify_body["status"] == "verified"
    assert verify_body["workspace_url"] == SINGLE_HOST_URL
    return signup_body, verify_body


def test_single_host_unauthenticated_guards_and_host_allowlist(single_host_env):
    app, _ = single_host_env
    # Even if a default tenant exists in the control DB, single-host mode must NEVER
    # fall back to DEFAULT_TENANT_SLUG for unauthenticated visitors.
    create_tenant(settings.DEFAULT_TENANT_SLUG, "Default Workspace", status="active")

    anon = TestClient(app, base_url=SINGLE_HOST_URL)

    cfg = anon.get("/tenant/config")
    assert cfg.status_code == 200
    cfg_data = cfg.json()
    assert cfg_data["single_host_mode"] is True
    assert cfg_data["host_kind"] == "single_host"
    assert cfg_data["host_role"] == "single_host"
    assert cfg_data["multi_tenant"] is True
    assert cfg_data["tenant"] is None

    for protected_path in (
        "/history",
        "/stats",
        "/stream",
        "/onboarding/status",
        "/tenant/usage",
        "/tickets/config",
        "/auth/me",
    ):
        resp = anon.get(protected_path)
        assert resp.status_code == 401, (
            f"Expected 401 on {protected_path}, got {resp.status_code}: {resp.text}"
        )

    # Unknown Host header is still strictly rejected by HostAllowlistMiddleware.
    evil = TestClient(app, base_url="https://evil.example.com")
    assert evil.get("/tenant/config").status_code == 404
    assert evil.get("/health").status_code == 404


def test_single_host_two_tenants_full_isolation_and_config(single_host_env):
    app, sent_emails = single_host_env
    acme_signup, _ = _signup_and_verify(
        app,
        sent_emails,
        display_name="Acme Corp",
        slug="acme",
        email="alice@acme.test",
        password="AcmePassword!2026",
    )
    globex_signup, _ = _signup_and_verify(
        app,
        sent_emails,
        display_name="Globex Inc",
        slug="globex",
        email="bob@globex.test",
        password="GlobexPassword!2026",
    )

    acme_id = acme_signup["tenant_id"]
    globex_id = globex_signup["tenant_id"]

    # Seed isolated tickets & secrets in each tenant.
    with tenant_context(acme_id):
        acme_ticket = TicketContext(
            ticket_id="tkt-acme-001",
            customer_email="cust@acme-customer.test",
            message_body="Acme checkout returns 500",
            created_at=datetime.datetime.now(datetime.timezone.utc),
            priority="urgent",
            tags=["billing"],
        )
        brief_a = _sample_brief("Acme billing failure", "acme-billing")
        db_ops.save_brief(acme_ticket, brief_a)
    save_tenant_secret(acme_id, "intercom_webhook", "acme_wh_secret_1234567890")

    with tenant_context(globex_id):
        globex_ticket = TicketContext(
            ticket_id="tkt-globex-002",
            customer_email="cust@globex-customer.test",
            message_body="Globex API timeout",
            created_at=datetime.datetime.now(datetime.timezone.utc),
            priority="normal",
            tags=["api"],
        )
        brief_g = _sample_brief("Globex gateway timeout", "globex-api")
        db_ops.save_brief(globex_ticket, brief_g)
    save_tenant_secret(globex_id, "intercom_webhook", "globex_wh_secret_9876543210")

    # Log in as Acme on the single host (no tenant_slug needed for unique email).
    acme_client = TestClient(app, base_url=SINGLE_HOST_URL)
    acme_login = acme_client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": "AcmePassword!2026"},
    )
    assert acme_login.status_code == 200, acme_login.text
    acme_csrf = acme_login.json()["csrf_token"]
    assert acme_login.json()["user"]["tenant_slug"] == "acme"

    # Log in as Globex on the exact SAME single host.
    globex_client = TestClient(app, base_url=SINGLE_HOST_URL)
    globex_login = globex_client.post(
        "/auth/login",
        json={"email": "bob@globex.test", "password": "GlobexPassword!2026"},
    )
    assert globex_login.status_code == 200, globex_login.text
    assert globex_login.json()["user"]["tenant_slug"] == "globex"

    # /tenant/config reflects each session's own workspace & webhook_url.
    acme_cfg = acme_client.get("/tenant/config").json()
    assert acme_cfg["single_host_mode"] is True
    assert acme_cfg["host_kind"] == "tenant"
    assert acme_cfg["tenant"]["slug"] == "acme"
    assert acme_cfg["tenant"]["display_name"] == "Acme Corp"
    assert acme_cfg["tenant"]["webhook_url"] == f"{SINGLE_HOST_URL}/webhook/intercom/acme"

    globex_cfg = globex_client.get("/tenant/config").json()
    assert globex_cfg["single_host_mode"] is True
    assert globex_cfg["host_kind"] == "tenant"
    assert globex_cfg["tenant"]["slug"] == "globex"
    assert (
        globex_cfg["tenant"]["webhook_url"]
        == f"{SINGLE_HOST_URL}/webhook/intercom/globex"
    )

    # Strict ticket, usage, and onboarding isolation.
    acme_history = acme_client.get("/history").json()
    assert [row["ticket_id"] for row in acme_history] == ["tkt-acme-001"]
    assert "globex" not in json.dumps(acme_history).lower()

    globex_history = globex_client.get("/history").json()
    assert [row["ticket_id"] for row in globex_history] == ["tkt-globex-002"]
    assert "acme" not in json.dumps(globex_history).lower()

    assert acme_client.get("/tenant/usage").json()["tenant_id"] == acme_id
    assert globex_client.get("/tenant/usage").json()["tenant_id"] == globex_id
    assert acme_client.get("/onboarding/status").json()["tenant_slug"] == "acme"
    assert globex_client.get("/onboarding/status").json()["tenant_slug"] == "globex"

    # Logout revokes Acme's session cleanly.
    logout_resp = acme_client.post(
        "/auth/logout",
        headers={
            "Origin": SINGLE_HOST_URL,
            "X-CSRF-Token": acme_csrf,
        },
    )
    assert logout_resp.status_code == 200
    assert acme_client.get("/history").status_code == 401
    assert acme_client.get("/tenant/config").json()["tenant"] is None


def test_single_host_path_scoped_webhook_isolation(single_host_env):
    app, sent_emails = single_host_env
    acme_signup, _ = _signup_and_verify(
        app,
        sent_emails,
        display_name="Acme Corp",
        slug="acme",
        email="owner@acme.test",
        password="AcmePassword!2026",
    )
    globex_signup, _ = _signup_and_verify(
        app,
        sent_emails,
        display_name="Globex Inc",
        slug="globex",
        email="owner@globex.test",
        password="GlobexPassword!2026",
    )

    acme_id = acme_signup["tenant_id"]
    globex_id = globex_signup["tenant_id"]
    acme_secret = "acme_super_secret_hmac_key_001"
    globex_secret = "globex_super_secret_hmac_key_002"
    save_tenant_secret(acme_id, "intercom_webhook", acme_secret)
    save_tenant_secret(globex_id, "intercom_webhook", globex_secret)

    client = TestClient(app, base_url=SINGLE_HOST_URL)

    # Bare /webhook/intercom without tenant slug fails with 404 in single-host mode.
    body_acme = _intercom_payload("wh-acme-1", "user@acme.test", "Help me")
    bare_resp = client.post(
        "/webhook/intercom",
        content=body_acme,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(body_acme, acme_secret),
        },
    )
    assert bare_resp.status_code == 404

    # Globex's secret CANNOT forge a webhook to /webhook/intercom/acme.
    forged = client.post(
        "/webhook/intercom/acme",
        content=body_acme,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(body_acme, globex_secret),
        },
    )
    assert forged.status_code == 401
    assert get_job_by_ticket(acme_id, "wh-acme-1") is None

    # Acme's valid HMAC queues job strictly for Acme.
    ok_acme = client.post(
        "/webhook/intercom/acme",
        content=body_acme,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(body_acme, acme_secret),
        },
    )
    assert ok_acme.status_code == 200, ok_acme.text
    assert ok_acme.json()["status"] == "queued"
    assert get_job_by_ticket(acme_id, "wh-acme-1") is not None
    assert get_job_by_ticket(globex_id, "wh-acme-1") is None

    # Duplicate retry is cleanly deduplicated.
    dup_acme = client.post(
        "/webhook/intercom/acme",
        content=body_acme,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(body_acme, acme_secret),
        },
    )
    assert dup_acme.status_code == 200
    assert dup_acme.json()["status"] == "duplicate_ignored"

    # Unknown slug -> 404; suspended -> 403; deleted -> 404.
    assert (
        client.post(
            "/webhook/intercom/unknown-co",
            content=body_acme,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_body(body_acme, acme_secret),
            },
        ).status_code
        == 404
    )

    update_tenant_status(globex_id, "suspended")
    body_globex = _intercom_payload("wh-globex-1", "user@globex.test", "Outage")
    assert (
        client.post(
            "/webhook/intercom/globex",
            content=body_globex,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_body(body_globex, globex_secret),
            },
        ).status_code
        == 403
    )

    delete_tenant(globex_id, archive=False)
    assert (
        client.post(
            "/webhook/intercom/globex",
            content=body_globex,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_body(body_globex, globex_secret),
            },
        ).status_code
        == 404
    )


def test_single_host_same_email_multi_workspace_login_no_enumeration(single_host_env):
    app, sent_emails = single_host_env
    shared_email = "founder@shared.test"
    shared_pw = "SharedSecretPass!2026"

    _signup_and_verify(
        app,
        sent_emails,
        display_name="Acme Corp",
        slug="acme",
        email=shared_email,
        password=shared_pw,
    )
    _signup_and_verify(
        app,
        sent_emails,
        display_name="Globex Inc",
        slug="globex",
        email=shared_email,
        password=shared_pw,
    )

    client = TestClient(app, base_url=SINGLE_HOST_URL)

    # Wrong password returns generic 401 (no enumeration of multi-workspace email).
    wrong_pw = client.post(
        "/auth/login",
        json={"email": shared_email, "password": "WrongPassword!9999"},
    )
    assert wrong_pw.status_code == 401
    assert wrong_pw.json() == {"detail": "Invalid email or password"}

    # Unknown email returns the exact same generic 401.
    unknown_email = client.post(
        "/auth/login",
        json={"email": "nobody@unknown.test", "password": "WrongPassword!9999"},
    )
    assert unknown_email.status_code == 401
    assert unknown_email.json() == {"detail": "Invalid email or password"}

    # Exact matching password in >1 workspaces without tenant_slug -> 409.
    ambiguous = client.post(
        "/auth/login",
        json={"email": shared_email, "password": shared_pw},
    )
    assert ambiguous.status_code == 409
    assert "workspace slug" in ambiguous.json()["detail"].lower()
    assert "acme" not in ambiguous.text.lower()
    assert "globex" not in ambiguous.text.lower()

    # Providing tenant_slug disambiguates cleanly into the requested workspace.
    login_acme = client.post(
        "/auth/login",
        json={
            "email": shared_email,
            "password": shared_pw,
            "tenant_slug": "acme",
        },
    )
    assert login_acme.status_code == 200
    assert login_acme.json()["user"]["tenant_slug"] == "acme"
    assert client.get("/auth/me").json()["tenant_slug"] == "acme"

    login_globex = client.post(
        "/auth/login",
        json={
            "email": shared_email,
            "password": shared_pw,
            "tenant_slug": "globex",
        },
    )
    assert login_globex.status_code == 200
    assert login_globex.json()["user"]["tenant_slug"] == "globex"
    assert client.get("/auth/me").json()["tenant_slug"] == "globex"

    # Distinct passwords for the same email across two workspaces:
    # reset globex's password so only acme matches shared_pw.
    before_reset_emails = len(sent_emails)
    reset_req = client.post(
        "/auth/password-reset/request",
        json={"email": shared_email, "tenant_slug": "globex"},
    )
    assert reset_req.status_code == 200
    assert len(sent_emails) == before_reset_emails + 1
    reset_token = _extract_token_from_text(sent_emails[-1]["text"])
    confirm_resp = client.post(
        "/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": "GlobexUniquePass!2026"},
    )
    assert confirm_resp.status_code == 200

    # Now shared_pw matches only acme -> 200 without tenant_slug!
    single_match = TestClient(app, base_url=SINGLE_HOST_URL).post(
        "/auth/login",
        json={"email": shared_email, "password": shared_pw},
    )
    assert single_match.status_code == 200
    assert single_match.json()["user"]["tenant_slug"] == "acme"


def test_single_host_totp_mfa_step_up_and_admin_auth(single_host_env):
    app, sent_emails = single_host_env
    _signup_and_verify(
        app,
        sent_emails,
        display_name="Acme MFA",
        slug="acme-mfa",
        email="mfa@acme.test",
        password="MfaStrongPassword!2026",
    )

    client = TestClient(app, base_url=SINGLE_HOST_URL)
    login_resp = client.post(
        "/auth/login",
        json={"email": "mfa@acme.test", "password": "MfaStrongPassword!2026"},
    )
    assert login_resp.status_code == 200
    csrf_token = login_resp.json()["csrf_token"]
    csrf_headers = {"Origin": SINGLE_HOST_URL, "X-CSRF-Token": csrf_token}

    # Enroll and confirm TOTP.
    enroll_resp = client.post("/auth/mfa/totp/enroll", headers=csrf_headers)
    assert enroll_resp.status_code == 200, enroll_resp.text
    secret_b32 = enroll_resp.json()["secret"]

    confirm_resp = client.post(
        "/auth/mfa/totp/confirm",
        json={"code": generate_totp_code(secret_b32)},
        headers=csrf_headers,
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    recovery_codes = confirm_resp.json()["recovery_codes"]
    assert len(recovery_codes) == 8

    # Regular tenant session is NOT allowed on /admin/me.
    assert client.get("/admin/me").status_code == 401

    # Fresh unauthenticated client performs password login -> MFA challenge -> MFA verify.
    fresh = TestClient(app, base_url=SINGLE_HOST_URL)
    step1 = fresh.post(
        "/auth/login",
        json={"email": "mfa@acme.test", "password": "MfaStrongPassword!2026"},
    )
    assert step1.status_code == 200
    step1_body = step1.json()
    assert step1_body["status"] == "mfa_required"
    assert step1_body["mfa_required"] is True
    challenge_token = step1_body["mfa_challenge_token"]

    # Complete MFA step-up using a recovery code (no session cookie / tenant_ctx is None).
    step2 = fresh.post(
        "/auth/mfa/verify",
        json={
            "mfa_challenge_token": challenge_token,
            "recovery_code": recovery_codes[0],
        },
    )
    assert step2.status_code == 200, step2.text
    assert step2.json()["status"] == "authenticated"
    assert step2.json()["user"]["tenant_slug"] == "acme-mfa"
    assert fresh.get("/auth/me").status_code == 200
    assert fresh.get("/auth/me").json()["tenant_slug"] == "acme-mfa"

    # Platform admin login works on the single host with dedicated admin cookie.
    create_platform_admin("admin@nexus.test", "PlatformAdminPass!2026")
    admin_client = TestClient(app, base_url=SINGLE_HOST_URL)
    admin_login = admin_client.post(
        "/admin/login",
        json={
            "email": "admin@nexus.test",
            "password": "PlatformAdminPass!2026",
        },
    )
    assert admin_login.status_code == 200, admin_login.text
    tenants_resp = admin_client.get("/admin/tenants")
    assert tenants_resp.status_code == 200
    slugs = [item["slug"] for item in tenants_resp.json()["tenants"]]
    assert "acme-mfa" in slugs


def test_subdomain_mode_unchanged_when_single_host_mode_disabled(tmp_path, monkeypatch):
    auth_rate_limiter.reset()
    master_key_hex = os.urandom(32).hex()
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "SINGLE_HOST_MODE", False)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,www.example.com,*.example.com",
    )
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", master_key_hex)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", False)
    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/sub_control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "sub_tenants"))

    init_control_db()
    acme, _ = create_tenant("acme", "Acme Subdomain", status="active")
    globex, _ = create_tenant("globex", "Globex Subdomain", status="active")
    save_tenant_secret(globex.id, "intercom_webhook", "globex_sub_secret_123456")

    app = create_app()

    apex = TestClient(app, base_url="https://example.com")
    apex_cfg = apex.get("/tenant/config").json()
    assert apex_cfg["host_role"] == "apex"
    assert apex_cfg["single_host_mode"] is False
    assert apex_cfg["tenant"] is None

    acme_host = TestClient(app, base_url="https://acme.example.com")
    acme_cfg = acme_host.get("/tenant/config").json()
    assert acme_cfg["host_role"] == "tenant"
    assert acme_cfg["single_host_mode"] is False
    assert acme_cfg["tenant"]["slug"] == acme.slug
    assert "webhook_url" not in acme_cfg["tenant"]

    # Cross-tenant path webhook on acme's subdomain MUST be rejected with 404.
    body = _intercom_payload("sub-tkt-1", "u@globex.test", "Cross-host attempt")
    cross = acme_host.post(
        "/webhook/intercom/globex",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(body, "globex_sub_secret_123456"),
        },
    )
    assert cross.status_code == 404
    assert get_tenant_by_slug("globex") is not None
    assert get_job_by_ticket(globex.id, "sub-tkt-1") is None
