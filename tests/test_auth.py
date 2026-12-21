"""Comprehensive tests for authentication, self-serve signup, sessions, and security controls."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from auth import email as auth_email
from auth import turnstile as auth_turnstile
from auth.audit import record_audit_event
from auth.passwords import PasswordValidationError, hash_password, validate_password_strength, verify_password
from auth.rate_limit import reset_auth_rate_limits
from auth.sessions import format_utc, hash_token, utc_now
from auth.tokens import (
    PURPOSE_EMAIL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    consume_email_token,
    create_email_token,
)
from config import settings
from db.control import get_control_session
from db.session import init_db
from main import create_app
from tenants.service import get_tenant_by_id, update_tenant_status
from tenants.slugs import RESERVED_SLUGS


def _extract_token_from_email(message: auth_email.EmailMessage) -> str:
    match = re.search(r"https?://\S+", message.text_body)
    assert match is not None, f"No URL found in email body: {message.text_body}"
    parsed = urlparse(match.group(0))
    tokens = parse_qs(parsed.query).get("token")
    assert tokens and tokens[0], f"No token query param in URL: {match.group(0)}"
    return tokens[0]


@pytest.fixture
def auth_env(monkeypatch, tmp_path):
    """Configure an isolated multi-tenant environment for auth tests."""
    reset_auth_rate_limits()
    auth_email.clear_outbox()
    monkeypatch.setattr(auth_email, "_http_transport", None)
    monkeypatch.setattr(auth_turnstile, "_http_transport", None)

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{tmp_path}/auth_control.db")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "auth_tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "example.com,*.example.com,testserver")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@example.com")
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "DAILY_TENANT_SIGNUP_CAP", 25)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 50)
    monkeypatch.setattr(settings, "LOGIN_LOCKOUT_THRESHOLD", 5)
    monkeypatch.setattr(settings, "LOGIN_LOCKOUT_MINUTES", 15)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    init_db()

    app = create_app()
    yield app

    reset_auth_rate_limits()
    auth_email.clear_outbox()


def _signup_and_verify(
    app,
    *,
    slug: str = "acme",
    display_name: str = "Acme Corp",
    email: str = "owner@acme.test",
    password: str = "CorrectHorseBatteryStaple99!",
    scheme: str = "https",
) -> tuple[dict, str]:
    apex = TestClient(app, base_url=f"{scheme}://example.com")
    resp = apex.post(
        "/auth/signup",
        json={
            "display_name": display_name,
            "slug": slug,
            "email": email,
            "password": password,
        },
    )
    assert resp.status_code == 201, resp.text
    signup_data = resp.json()

    outbox = auth_email.get_outbox()
    assert outbox, "Expected verification email in outbox"
    verify_token = _extract_token_from_email(outbox[-1])

    tenant_client = TestClient(app, base_url=f"{scheme}://{slug}.example.com")
    verify_resp = tenant_client.post("/auth/verify-email", json={"token": verify_token})
    assert verify_resp.status_code == 200, verify_resp.text
    return signup_data, verify_token


def test_full_signup_verify_login_me_logout_lifecycle(auth_env, caplog):
    caplog.set_level(logging.INFO)
    app = auth_env
    password = "SuperSecurePassword!2026"

    apex = TestClient(app, base_url="https://example.com")
    signup_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Acme Support",
            "slug": "acme",
            "email": "Owner@Acme.Test",
            "password": password,
        },
    )
    assert signup_resp.status_code == 201
    signup_body = signup_resp.json()
    assert signup_body["status"] == "pending_verification"
    assert signup_body["slug"] == "acme"
    assert signup_body["email"] == "owner@acme.test"
    assert "token" not in json.dumps(signup_body).lower()
    assert password not in json.dumps(signup_body)

    tenant_id = signup_body["tenant_id"]
    tenant = get_tenant_by_id(tenant_id)
    assert tenant is not None
    assert tenant.status == "pending"

    # Unverified user cannot log in.
    acme = TestClient(app, base_url="https://acme.example.com")
    unverified_login = acme.post(
        "/auth/login",
        json={"email": "owner@acme.test", "password": password},
    )
    assert unverified_login.status_code == 401
    assert unverified_login.json() == {"detail": "Invalid email or password"}

    # Verify email promotes tenant to active and verifies user.
    verify_email_msg = auth_email.get_outbox()[-1]
    verify_token = _extract_token_from_email(verify_email_msg)
    verify_resp = acme.post("/auth/verify-email", json={"token": verify_token})
    assert verify_resp.status_code == 200
    assert verify_resp.json()["status"] == "verified"

    tenant_after = get_tenant_by_id(tenant_id)
    assert tenant_after is not None
    assert tenant_after.status == "active"

    # Password in DB is Argon2id hash, never plaintext.
    with get_control_session() as conn:
        user_row = conn.execute(
            "SELECT id, password_hash, email_verified_at FROM users WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
    assert user_row is not None
    assert user_row["password_hash"].startswith("$argon2id$")
    assert password not in user_row["password_hash"]
    assert user_row["email_verified_at"] is not None

    # Login succeeds and sets host-only cookie.
    login_resp = acme.post(
        "/auth/login",
        json={"email": "owner@acme.test", "password": password},
    )
    assert login_resp.status_code == 200
    login_body = login_resp.json()
    csrf_token = login_body["csrf_token"]
    assert login_body["user"]["email"] == "owner@acme.test"
    assert login_body["user"]["role"] == "owner"
    assert login_body["user"]["tenant_id"] == tenant_id
    assert login_body["user"]["tenant_slug"] == "acme"

    raw_cookie = login_resp.cookies.get(settings.SESSION_COOKIE_NAME)
    assert raw_cookie

    # Session stored in DB is ONLY SHA-256 hash, never plaintext cookie.
    with get_control_session() as conn:
        session_row = conn.execute(
            "SELECT token_hash, revoked_at FROM sessions WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
    assert session_row is not None
    assert session_row["token_hash"] == hash_token(raw_cookie)
    assert session_row["token_hash"] != raw_cookie
    assert session_row["revoked_at"] is None

    # /auth/me returns authenticated user without secrets.
    me_resp = acme.get("/auth/me")
    assert me_resp.status_code == 200
    me_body = me_resp.json()
    assert me_body["id"] == user_row["id"]
    assert me_body["email"] == "owner@acme.test"
    assert me_body["tenant_id"] == tenant_id
    assert me_body["tenant_slug"] == "acme"
    assert me_body["csrf_token"] == csrf_token
    assert "password" not in json.dumps(me_body).lower()
    assert raw_cookie not in json.dumps(me_body)

    # Logout with valid Origin and X-CSRF-Token revokes session.
    logout_resp = acme.post(
        "/auth/logout",
        headers={
            "Origin": "https://acme.example.com",
            "X-CSRF-Token": csrf_token,
        },
    )
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"status": "logged_out"}

    # Revoked session cannot access /auth/me even if cookie is replayed.
    replay_client = TestClient(app, base_url="https://acme.example.com")
    replay_client.cookies.set(settings.SESSION_COOKIE_NAME, raw_cookie)
    assert replay_client.get("/auth/me").status_code == 401

    # Verify audit log actions and zero token/password leaks in logs or audit details.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ? ORDER BY created_at ASC",
            (tenant_id,),
        ).fetchall()
    actions = [row["action"] for row in audit_rows]
    assert "auth.signup" in actions
    assert "auth.email_verified" in actions
    assert "auth.login" in actions
    assert "auth.logout" in actions

    all_audit_text = " ".join(row["detail_json"] for row in audit_rows)
    all_log_text = caplog.text
    for secret in (password, verify_token, raw_cookie, csrf_token):
        assert secret not in all_audit_text
        assert secret not in all_log_text


def test_duplicate_slug_and_verification_resend(auth_env):
    app = auth_env
    apex = TestClient(app, base_url="https://example.com")
    first = apex.post(
        "/auth/signup",
        json={
            "display_name": "Dup Co",
            "slug": "dupco",
            "email": "first@dupco.test",
            "password": "UniquePasswordForDup1!",
        },
    )
    assert first.status_code == 201

    # Duplicate slug rejected cleanly with 409 without leaking existing owner details.
    dup = apex.post(
        "/auth/signup",
        json={
            "display_name": "Another Co",
            "slug": "dupco",
            "email": "second@other.test",
            "password": "UniquePasswordForDup2!",
        },
    )
    assert dup.status_code == 409
    assert "first@dupco.test" not in dup.text

    # Verification resend returns identical generic response for existing and unknown email.
    auth_email.clear_outbox()
    dupco = TestClient(app, base_url="https://dupco.example.com")
    existing_resend = dupco.post(
        "/auth/verify-email/resend",
        json={"email": "first@dupco.test"},
    )
    unknown_resend = dupco.post(
        "/auth/verify-email/resend",
        json={"email": "nobody@dupco.test"},
    )
    assert existing_resend.status_code == unknown_resend.status_code == 200
    assert existing_resend.json() == unknown_resend.json()
    assert len(auth_email.get_outbox()) == 1
    assert auth_email.get_outbox()[0].to == "first@dupco.test"


def test_host_only_cookie_attributes_over_https(auth_env):
    app = auth_env
    password = "HttpsCookieCheckPassword2026!"
    _signup_and_verify(app, slug="secureco", email="admin@secureco.test", password=password, scheme="https")

    https_client = TestClient(app, base_url="https://secureco.example.com")
    login_resp = https_client.post(
        "/auth/login",
        json={"email": "admin@secureco.test", "password": password},
    )
    assert login_resp.status_code == 200

    set_cookie_headers = login_resp.headers.get_list("set-cookie")
    assert len(set_cookie_headers) == 1
    header = set_cookie_headers[0]
    lowered = header.lower()

    assert header.startswith("__Secure-nexus_session=")
    assert "domain=" not in lowered
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert "path=/" in lowered
    assert "; secure" in lowered


def test_cross_tenant_session_cookie_is_rejected(auth_env):
    app = auth_env
    password = "TenantIsolationPassword2026!"
    _signup_and_verify(app, slug="alpha", email="user@alpha.test", password=password)
    _signup_and_verify(app, slug="beta", email="user@beta.test", password=password)

    alpha = TestClient(app, base_url="https://alpha.example.com")
    login_resp = alpha.post(
        "/auth/login",
        json={"email": "user@alpha.test", "password": password},
    )
    assert login_resp.status_code == 200
    alpha_cookie = login_resp.cookies.get(settings.SESSION_COOKIE_NAME)
    alpha_csrf = login_resp.json()["csrf_token"]
    assert alpha_cookie

    # Cookie works on alpha.
    assert alpha.get("/auth/me").status_code == 200

    # Same cookie fails on beta host.
    beta = TestClient(app, base_url="https://beta.example.com")
    beta.cookies.set(settings.SESSION_COOKIE_NAME, alpha_cookie)
    assert beta.get("/auth/me").status_code == 401
    assert (
        beta.post(
            "/auth/logout",
            headers={
                "Origin": "https://beta.example.com",
                "X-CSRF-Token": alpha_csrf,
            },
        ).status_code
        == 401
    )

    # Same cookie fails on apex host.
    apex = TestClient(app, base_url="https://example.com")
    apex.cookies.set(settings.SESSION_COOKIE_NAME, alpha_cookie)
    assert apex.get("/auth/me").status_code == 401


def test_password_reset_revokes_all_sessions_and_token_cannot_be_reused(auth_env, caplog):
    caplog.set_level(logging.INFO)
    app = auth_env
    old_password = "InitialPasswordForReset2026!"
    new_password = "BrandNewPasswordAfterReset2026!"
    signup_data, _ = _signup_and_verify(
        app,
        slug="resetco",
        email="owner@resetco.test",
        password=old_password,
    )
    tenant_id = signup_data["tenant_id"]

    # Create two independent sessions for the same user.
    client_one = TestClient(app, base_url="https://resetco.example.com")
    client_two = TestClient(app, base_url="https://resetco.example.com")
    assert client_one.post(
        "/auth/login",
        json={"email": "owner@resetco.test", "password": old_password},
    ).status_code == 200
    assert client_two.post(
        "/auth/login",
        json={"email": "owner@resetco.test", "password": old_password},
    ).status_code == 200
    assert client_one.get("/auth/me").status_code == 200
    assert client_two.get("/auth/me").status_code == 200

    auth_email.clear_outbox()
    reset_req = client_one.post(
        "/auth/password-reset/request",
        json={"email": "owner@resetco.test"},
    )
    assert reset_req.status_code == 200
    assert reset_req.json() == {
        "status": "ok",
        "message": "If an account exists, a reset email has been sent.",
    }

    outbox = auth_email.get_outbox()
    assert len(outbox) == 1
    reset_token = _extract_token_from_email(outbox[0])

    # Confirm password reset.
    confirm_resp = client_one.post(
        "/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": new_password},
    )
    assert confirm_resp.status_code == 200

    # Both previously active sessions are now revoked.
    assert client_one.get("/auth/me").status_code == 401
    assert client_two.get("/auth/me").status_code == 401

    # Reusing the reset token fails.
    reuse_resp = client_one.post(
        "/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": "AnotherNewPassword2026!"},
    )
    assert reuse_resp.status_code == 400

    # Old password fails, new password succeeds.
    assert client_one.post(
        "/auth/login",
        json={"email": "owner@resetco.test", "password": old_password},
    ).status_code == 401
    assert client_one.post(
        "/auth/login",
        json={"email": "owner@resetco.test", "password": new_password},
    ).status_code == 200

    # Audit log recorded password reset with 2 revoked sessions and no secret leakage.
    with get_control_session() as conn:
        reset_audit = conn.execute(
            "SELECT detail_json FROM audit_log WHERE tenant_id = ? AND action = 'auth.password_reset'",
            (tenant_id,),
        ).fetchone()
    assert reset_audit is not None
    detail = json.loads(reset_audit["detail_json"])
    assert detail["revoked_sessions"] == 2
    assert reset_token not in reset_audit["detail_json"]
    assert new_password not in reset_audit["detail_json"]
    assert reset_token not in caplog.text
    assert new_password not in caplog.text


def test_email_tokens_cannot_be_reused_expired_or_consumed_concurrently(auth_env):
    app = auth_env
    signup_data, verify_token = _signup_and_verify(
        app,
        slug="tokenco",
        email="owner@tokenco.test",
        password="TokenSafetyPassword2026!",
    )
    tenant_id = signup_data["tenant_id"]

    # Reusing verification token returns 400.
    client = TestClient(app, base_url="https://tokenco.example.com")
    assert client.post("/auth/verify-email", json={"token": verify_token}).status_code == 400

    with get_control_session() as conn:
        user_id = conn.execute(
            "SELECT id FROM users WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()["id"]

    # Expired verification token fails.
    expired_verify = create_email_token(tenant_id, user_id, PURPOSE_EMAIL_VERIFY)
    expired_reset = create_email_token(tenant_id, user_id, PURPOSE_PASSWORD_RESET)
    past = format_utc(utc_now() - timedelta(minutes=5))
    with get_control_session() as conn:
        conn.execute(
            "UPDATE email_tokens SET expires_at = ? WHERE id IN (?, ?)",
            (past, expired_verify.token_id, expired_reset.token_id),
        )

    assert client.post("/auth/verify-email", json={"token": expired_verify.raw_token}).status_code == 400
    assert (
        client.post(
            "/auth/password-reset/confirm",
            json={"token": expired_reset.raw_token, "new_password": "ValidNewPassword2026!"},
        ).status_code
        == 400
    )

    # Cross-purpose misuse fails.
    verify_only = create_email_token(tenant_id, user_id, PURPOSE_EMAIL_VERIFY)
    assert (
        client.post(
            "/auth/password-reset/confirm",
            json={"token": verify_only.raw_token, "new_password": "ValidNewPassword2026!"},
        ).status_code
        == 400
    )

    # Concurrent consumption allows strictly one winner.
    race_token = create_email_token(tenant_id, user_id, PURPOSE_PASSWORD_RESET)

    def attempt_consume(_):
        return consume_email_token(race_token.raw_token, PURPOSE_PASSWORD_RESET)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt_consume, range(6)))

    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert winners[0].token_id == race_token.token_id


def test_csrf_and_origin_enforcement_on_state_changing_auth_routes(auth_env):
    app = auth_env
    password = "CsrfProtectionPassword2026!"
    _signup_and_verify(app, slug="csrfco", email="owner@csrfco.test", password=password)

    client = TestClient(app, base_url="https://csrfco.example.com")
    login_resp = client.post(
        "/auth/login",
        json={"email": "owner@csrfco.test", "password": password},
    )
    assert login_resp.status_code == 200
    csrf_token = login_resp.json()["csrf_token"]

    # Missing CSRF token -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={"Origin": "https://csrfco.example.com"},
        ).status_code
        == 403
    )

    # Wrong CSRF token -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={
                "Origin": "https://csrfco.example.com",
                "X-CSRF-Token": "wrong-csrf-token",
            },
        ).status_code
        == 403
    )

    # Cross-site Origin -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={
                "Origin": "https://evil.example",
                "X-CSRF-Token": csrf_token,
            },
        ).status_code
        == 403
    )

    # Sibling tenant Origin -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={
                "Origin": "https://other.example.com",
                "X-CSRF-Token": csrf_token,
            },
        ).status_code
        == 403
    )

    # Null Origin -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={
                "Origin": "null",
                "X-CSRF-Token": csrf_token,
            },
        ).status_code
        == 403
    )

    # Missing both Origin and Referer -> 403.
    assert (
        client.post(
            "/auth/logout",
            headers={"X-CSRF-Token": csrf_token},
        ).status_code
        == 403
    )

    # Same-origin Referer fallback with valid CSRF token -> 200.
    assert (
        client.post(
            "/auth/logout",
            headers={
                "Referer": "https://csrfco.example.com/settings",
                "X-CSRF-Token": csrf_token,
            },
        ).status_code
        == 200
    )


def test_turnstile_verification_rejects_bots_and_fails_closed(auth_env, monkeypatch):
    app = auth_env
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", True)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "turnstile-test-secret")

    # Pre-create a workspace to verify Turnstile runs before slug existence checks.
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    _signup_and_verify(app, slug="existing", email="a@existing.test")

    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", True)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "turnstile-test-secret")

    apex = TestClient(app, base_url="https://example.com")

    # Missing token returns explicit Turnstile error even on existing slug (no leak).
    missing_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Existing Co",
            "slug": "existing",
            "email": "attacker@evil.test",
            "password": "ValidPassword123456!",
        },
    )
    assert missing_resp.status_code == 403
    assert "turnstile" in missing_resp.json()["detail"].lower()

    # Cloudflare rejection returns explicit Turnstile error without leaking slug.
    def reject_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == auth_turnstile.TURNSTILE_VERIFY_URL
        return httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})

    monkeypatch.setattr(auth_turnstile, "_http_transport", httpx.MockTransport(reject_handler))
    rejected_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Existing Co",
            "slug": "existing",
            "email": "attacker@evil.test",
            "password": "ValidPassword123456!",
            "turnstile_token": "bot-token",
        },
    )
    assert rejected_resp.status_code == 403
    assert "turnstile" in rejected_resp.json()["detail"].lower()

    # Cloudflare success allows signup.
    captured_payload: dict[str, str] = {}

    def accept_handler(request: httpx.Request) -> httpx.Response:
        parsed = parse_qs(request.content.decode("utf-8"))
        captured_payload["secret"] = parsed["secret"][0]
        captured_payload["response"] = parsed["response"][0]
        return httpx.Response(200, json={"success": True})

    monkeypatch.setattr(auth_turnstile, "_http_transport", httpx.MockTransport(accept_handler))
    ok_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Human Corp",
            "slug": "humanco",
            "email": "human@humanco.test",
            "password": "ValidPassword123456!",
            "turnstile_token": "valid-human-token",
        },
    )
    assert ok_resp.status_code == 201
    assert captured_payload == {
        "secret": "turnstile-test-secret",
        "response": "valid-human-token",
    }

    # Production mode without secret fails closed with 503.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    closed_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Prod Corp",
            "slug": "prodco",
            "email": "owner@prodco.test",
            "password": "ValidPassword123456!",
            "turnstile_token": "anything",
        },
    )
    assert closed_resp.status_code == 503


def test_rate_limits_lockout_daily_cap_and_signup_kill_switch(auth_env, monkeypatch):
    app = auth_env
    apex = TestClient(app, base_url="https://example.com")

    # 1. SIGNUP_ENABLED=False kill switch.
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", False)
    disabled_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Blocked Corp",
            "slug": "blockedco",
            "email": "owner@blockedco.test",
            "password": "ValidPassword123456!",
        },
    )
    assert disabled_resp.status_code == 503
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", True)

    # 2. Global daily tenant signup cap.
    monkeypatch.setattr(settings, "DAILY_TENANT_SIGNUP_CAP", 1)
    first_signup = apex.post(
        "/auth/signup",
        json={
            "display_name": "First Co",
            "slug": "firstco",
            "email": "one@firstco.test",
            "password": "ValidPassword123456!",
        },
    )
    assert first_signup.status_code == 201
    cap_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Second Co",
            "slug": "secondco",
            "email": "two@secondco.test",
            "password": "ValidPassword123456!",
        },
    )
    assert cap_resp.status_code == 429
    monkeypatch.setattr(settings, "DAILY_TENANT_SIGNUP_CAP", 25)

    # Verify firstco so we can test login lockout and rate limits.
    verify_token = _extract_token_from_email(auth_email.get_outbox()[-1])
    firstco = TestClient(app, base_url="https://firstco.example.com")
    assert firstco.post("/auth/verify-email", json={"token": verify_token}).status_code == 200

    # 3. Login lockout after consecutive failures.
    reset_auth_rate_limits()
    monkeypatch.setattr(settings, "LOGIN_LOCKOUT_THRESHOLD", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 50)
    for _ in range(3):
        bad = firstco.post(
            "/auth/login",
            json={"email": "one@firstco.test", "password": "WrongPassword1234!"},
        )
        assert bad.status_code == 401

    locked = firstco.post(
        "/auth/login",
        json={"email": "one@firstco.test", "password": "ValidPassword123456!"},
    )
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0

    # 4. Per-IP rate limit.
    reset_auth_rate_limits()
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 2)
    assert firstco.post("/auth/password-reset/request", json={"email": "a@firstco.test"}).status_code == 200
    assert firstco.post("/auth/password-reset/request", json={"email": "b@firstco.test"}).status_code == 200
    ip_limited = firstco.post("/auth/password-reset/request", json={"email": "c@firstco.test"})
    assert ip_limited.status_code == 429
    assert int(ip_limited.headers["retry-after"]) > 0

    # 5. Per-email rate limit across distinct client IPs.
    reset_auth_rate_limits()
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 2)
    assert (
        firstco.post(
            "/auth/password-reset/request",
            json={"email": "victim@firstco.test"},
            headers={"X-Forwarded-For": "198.51.100.1"},
        ).status_code
        == 200
    )
    assert (
        firstco.post(
            "/auth/password-reset/request",
            json={"email": "victim@firstco.test"},
            headers={"X-Forwarded-For": "198.51.100.2"},
        ).status_code
        == 200
    )
    email_limited = firstco.post(
        "/auth/password-reset/request",
        json={"email": "victim@firstco.test"},
        headers={"X-Forwarded-For": "198.51.100.3"},
    )
    assert email_limited.status_code == 429


def test_anti_enumeration_on_login_and_password_reset(auth_env):
    app = auth_env
    password = "AntiEnumPassword2026!"
    _signup_and_verify(app, slug="enumco", email="verified@enumco.test", password=password)

    # Also add an unverified user in the same tenant.
    enumco = TestClient(app, base_url="https://enumco.example.com")
    unknown_login = enumco.post(
        "/auth/login",
        json={"email": "doesnotexist@enumco.test", "password": password},
    )
    wrong_pw_login = enumco.post(
        "/auth/login",
        json={"email": "verified@enumco.test", "password": "DefinitelyWrongPassword!"},
    )
    assert unknown_login.status_code == wrong_pw_login.status_code == 401
    assert unknown_login.json() == wrong_pw_login.json() == {"detail": "Invalid email or password"}

    # Password reset request returns identical response for known and unknown emails.
    auth_email.clear_outbox()
    known_reset = enumco.post(
        "/auth/password-reset/request",
        json={"email": "verified@enumco.test"},
    )
    unknown_reset = enumco.post(
        "/auth/password-reset/request",
        json={"email": "nobody@enumco.test"},
    )
    assert known_reset.status_code == unknown_reset.status_code == 200
    assert known_reset.json() == unknown_reset.json()
    # Only the verified existing account received an email.
    assert len(auth_email.get_outbox()) == 1
    assert auth_email.get_outbox()[0].to == "verified@enumco.test"


def test_reserved_slugs_and_weak_passwords_rejected(auth_env):
    app = auth_env
    apex = TestClient(app, base_url="https://example.com")

    assert len(RESERVED_SLUGS) == 18
    for slug in sorted(RESERVED_SLUGS):
        reset_auth_rate_limits()
        resp = apex.post(
            "/auth/signup",
            json={
                "display_name": f"Company {slug}",
                "slug": slug,
                "email": f"owner@{slug}.test",
                "password": "StrongEnoughPassword123!",
            },
        )
        assert resp.status_code == 400, f"Reserved slug {slug!r} should be rejected"

    reset_auth_rate_limits()
    for bad_password in ("short123", " " * 14, "a" * 129):
        resp = apex.post(
            "/auth/signup",
            json={
                "display_name": "Weak Pass Co",
                "slug": "weakpass",
                "email": "owner@weakpass.test",
                "password": bad_password,
            },
        )
        assert resp.status_code == 400

    with pytest.raises(PasswordValidationError):
        validate_password_strength("too-short")
    hashed = hash_password("StrongPasswordForUnitTest!")
    assert verify_password(hashed, "StrongPasswordForUnitTest!") is True
    assert verify_password(hashed, "WrongPasswordForUnitTest!") is False
    assert verify_password(None, "AnythingAtAll1234!") is False


def test_suspended_tenant_cannot_login_use_session_or_receive_webhooks(auth_env):
    app = auth_env
    password = "SuspendedTenantPassword2026!"
    signup_data, _ = _signup_and_verify(
        app,
        slug="suspendco",
        email="owner@suspendco.test",
        password=password,
    )
    tenant_id = signup_data["tenant_id"]

    client = TestClient(app, base_url="https://suspendco.example.com")
    login_resp = client.post(
        "/auth/login",
        json={"email": "owner@suspendco.test", "password": password},
    )
    assert login_resp.status_code == 200
    assert client.get("/auth/me").status_code == 200

    # Suspend the tenant.
    update_tenant_status(tenant_id, "suspended")

    # Suspended tenant host is rejected with 404 before routing.
    assert client.get("/auth/me").status_code == 404

    # Fresh login is rejected with 404 and issues no session cookie.
    fresh = TestClient(app, base_url="https://suspendco.example.com")
    suspended_login = fresh.post(
        "/auth/login",
        json={"email": "owner@suspendco.test", "password": password},
    )
    assert suspended_login.status_code == 404
    assert settings.SESSION_COOKIE_NAME not in suspended_login.cookies

    # Webhook delivery to suspended tenant is rejected with 404.
    webhook_resp = fresh.post(
        "/webhook/intercom",
        json={"data": {"item": {"id": "t_1"}}},
        headers={"X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert webhook_resp.status_code == 404


@pytest.mark.asyncio
async def test_email_delivery_brevo_and_resend_and_no_secret_logs(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    secret_token = "raw-verification-secret-token-xyz123"
    brevo_key = "xkeysib-secret-brevo-key"
    resend_key = "re_secret_resend_key"

    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@nexus.test")

    # Brevo adapter.
    brevo_captured: dict = {}

    def brevo_handler(request: httpx.Request) -> httpx.Response:
        brevo_captured["url"] = str(request.url)
        brevo_captured["api_key"] = request.headers.get("api-key")
        brevo_captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(201, json={"messageId": "<msg-1>"})

    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(settings, "BREVO_API_KEY", brevo_key)
    await auth_email.send_verification_email(
        to_email="founder@acme.test",
        tenant_slug="acme",
        display_name="Acme",
        raw_token=secret_token,
        base_url="https://acme.example.com",
        transport=httpx.MockTransport(brevo_handler),
    )
    assert brevo_captured["url"] == auth_email.BREVO_API_URL
    assert brevo_captured["api_key"] == brevo_key
    assert brevo_captured["body"]["sender"]["email"] == "noreply@nexus.test"
    assert brevo_captured["body"]["to"] == [{"email": "founder@acme.test"}]
    assert secret_token in brevo_captured["body"]["textContent"]

    # Resend adapter.
    resend_captured: dict = {}

    def resend_handler(request: httpx.Request) -> httpx.Response:
        resend_captured["url"] = str(request.url)
        resend_captured["auth"] = request.headers.get("authorization")
        resend_captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"id": "re_123"})

    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", resend_key)
    await auth_email.send_password_reset_email(
        to_email="founder@acme.test",
        tenant_slug="acme",
        raw_token=secret_token,
        base_url="https://acme.example.com",
        transport=httpx.MockTransport(resend_handler),
    )
    assert resend_captured["url"] == auth_email.RESEND_API_URL
    assert resend_captured["auth"] == f"Bearer {resend_key}"
    assert resend_captured["body"]["from"] == "noreply@nexus.test"
    assert resend_captured["body"]["to"] == ["founder@acme.test"]
    assert secret_token in resend_captured["body"]["text"]

    # Production rejects EMAIL_PROVIDER=none.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    with pytest.raises(auth_email.EmailDeliveryError):
        await auth_email.send_verification_email(
            to_email="founder@acme.test",
            tenant_slug="acme",
            display_name="Acme",
            raw_token=secret_token,
            base_url="https://acme.example.com",
        )

    # Zero tokens or API keys logged.
    assert secret_token not in caplog.text
    assert brevo_key not in caplog.text
    assert resend_key not in caplog.text


def test_audit_writer_strips_sensitive_keys(auth_env):
    event_id = record_audit_event(
        action="auth.custom_check",
        actor_type="user",
        actor_id="usr_test",
        detail={
            "safe": "kept",
            "password": "secret-password",
            "raw_token": "secret-token",
            "nested": {"api_key": "secret-key", "ok": True},
        },
        ip_address="127.0.0.1",
    )
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT detail_json FROM audit_log WHERE id = ?",
            (event_id,),
        ).fetchone()
    assert row is not None
    parsed = json.loads(row["detail_json"])
    assert parsed == {"nested": {"ok": True}, "safe": "kept"}


def test_malformed_origin_and_non_ascii_csrf_return_403(auth_env):
    app = auth_env
    password = "CsrfEdgePassword!2026"
    _signup_and_verify(app, slug="csrfedge", email="owner@csrfedge.test", password=password)

    client = TestClient(app, base_url="https://csrfedge.example.com")
    login_resp = client.post(
        "/auth/login",
        json={"email": "owner@csrfedge.test", "password": password},
    )
    assert login_resp.status_code == 200
    csrf_token = login_resp.json()["csrf_token"]

    # Malformed Origin URL must return 403, not 500 ValueError.
    bad_origin_resp = client.post(
        "/auth/logout",
        headers={
            "Origin": "https://[bad",
            "X-CSRF-Token": csrf_token,
        },
    )
    assert bad_origin_resp.status_code == 403

    # Non-ASCII CSRF token (raw latin-1 bytes decoded by Starlette) must return 403, not 500 TypeError.
    from fastapi import HTTPException
    from starlette.requests import Request as StarletteRequest
    from auth.csrf import validate_csrf_token

    fake_req = StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/logout",
            "headers": [(b"x-csrf-token", b"\xc3\xa9invalid")],
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        validate_csrf_token(fake_req, csrf_token)
    assert exc_info.value.status_code == 403


def test_signup_email_failure_returns_recoverable_pending_response(auth_env, monkeypatch):
    app = auth_env

    async def fail_email(**kwargs):
        raise auth_email.EmailDeliveryError("upstream down")

    monkeypatch.setattr("api.auth.send_verification_email", fail_email)

    apex = TestClient(app, base_url="https://example.com")
    resp = apex.post(
        "/auth/signup",
        json={
            "display_name": "Mail Fail Co",
            "slug": "mailfail",
            "email": "owner@mailfail.test",
            "password": "RecoverablePassword!2026",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "pending_verification"
    assert body["email_sent"] is False
    assert "resend" in body["message"].lower()


def test_turnstile_skips_in_local_demo_mode_but_enforces_in_production(auth_env, monkeypatch):
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "secret-key")
    assert auth_turnstile.is_turnstile_required() is False

    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    assert auth_turnstile.is_turnstile_required() is True
