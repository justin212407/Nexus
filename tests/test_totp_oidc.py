"""Comprehensive tests for TOTP 2FA and Google/Microsoft OIDC SSO (Issue #44 Part 2)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from auth import email as auth_email
from auth import oidc as auth_oidc
from auth import totp as auth_totp
from auth.passwords import hash_password
from auth.rate_limit import reset_auth_rate_limits
from auth.sessions import format_utc, utc_now
from config import settings
from db.control import get_control_session
from db.session import init_db
from main import create_app
from tenants.secrets import SecretDecryptionError
from tenants.service import create_tenant


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _int_to_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64url(value.to_bytes(length, "big"))


def _generate_rsa_jwk_pair(kid: str = "test-kid-1") -> tuple[rsa.RSAPrivateKey, dict]:
    """Generate a synthetic 2048-bit RSA keypair dynamically at test time."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": _int_to_b64url(pub_numbers.n),
        "e": _int_to_b64url(pub_numbers.e),
    }
    return private_key, jwk


def _sign_rs256_jwt(
    private_key: rsa.RSAPrivateKey,
    claims: dict,
    *,
    kid: str = "test-kid-1",
    alg: str = "RS256",
) -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{payload_b64}.{_b64url(signature)}"


def _create_verified_user(
    tenant_id: str,
    *,
    user_id: str,
    email: str,
    password: str = "CorrectHorseBatteryStaple99!",
    role: str = "owner",
    verified: bool = True,
) -> None:
    now_str = format_utc(utc_now())
    pw_hash = hash_password(password)
    verified_at = now_str if verified else None
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, tenant_id, email.lower(), pw_hash, role, verified_at, now_str, now_str),
        )


def _csrf_headers(base_url: str, csrf_token: str) -> dict[str, str]:
    return {
        "Origin": base_url,
        "X-CSRF-Token": csrf_token,
    }


@pytest.fixture
def mfa_oidc_env(monkeypatch, tmp_path):
    """Configure an isolated multi-tenant environment with master key and OIDC test settings."""
    reset_auth_rate_limits()
    auth_email.clear_outbox()
    auth_oidc.clear_jwks_cache()
    monkeypatch.setattr(auth_oidc, "_http_transport", None)

    master_key_path = tmp_path / "totp_master.key"
    master_key_path.write_text(
        f"{base64.b64encode(os.urandom(32)).decode('ascii')}\n",
        encoding="utf-8",
    )
    os.chmod(master_key_path, 0o600)

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{tmp_path}/control.db")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(master_key_path))
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "example.com,*.example.com,testserver")
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(settings, "MFA_CHALLENGE_TTL_SECONDS", 300)
    monkeypatch.setattr(settings, "TOTP_ISSUER", "NEXUS")
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_GOOGLE_CLIENT_ID", "oidc-test-client-id-google")
    monkeypatch.setattr(settings, "OIDC_GOOGLE_CLIENT_SECRET", "oidc-test-client-secret-google")
    monkeypatch.setattr(settings, "OIDC_MICROSOFT_CLIENT_ID", "oidc-test-client-id-microsoft")
    monkeypatch.setattr(settings, "OIDC_MICROSOFT_CLIENT_SECRET", "oidc-test-client-secret-microsoft")
    monkeypatch.setattr(settings, "OIDC_MICROSOFT_TENANT", "common")

    init_db()
    tenant_a, _ = create_tenant("acme", "Acme Corp", status="active")
    tenant_b, _ = create_tenant("globex", "Globex Inc", status="active")

    app = create_app()
    yield {
        "app": app,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "tmp_path": tmp_path,
    }

    reset_auth_rate_limits()
    auth_oidc.clear_jwks_cache()
    monkeypatch.setattr(auth_oidc, "_http_transport", None)


# ---------------------------------------------------------------------------
# TOTP Unit Tests (RFC 6238 vectors, encryption AAD, URI encoding)
# ---------------------------------------------------------------------------


def test_rfc6238_sha1_test_vectors_and_otpauth_uri():
    # RFC 6238 Appendix B 20-byte ASCII seed "12345678901234567890" -> base32
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert auth_totp.generate_totp_code(rfc_secret, timestamp=59) == "287082"
    assert auth_totp.generate_totp_code(rfc_secret, timestamp=1111111109) == "081804"
    assert auth_totp.generate_totp_code(rfc_secret, timestamp=1234567890) == "005924"

    # +/- 1 step skew window accepted; +/- 2 steps rejected.
    step_code_prev = auth_totp.generate_totp_code(rfc_secret, timestamp=1234567890 - 30)
    step_code_next = auth_totp.generate_totp_code(rfc_secret, timestamp=1234567890 + 30)
    step_code_far = auth_totp.generate_totp_code(rfc_secret, timestamp=1234567890 + 60)

    assert auth_totp.verify_totp_code(rfc_secret, step_code_prev, timestamp=1234567890) is not None
    assert auth_totp.verify_totp_code(rfc_secret, step_code_next, timestamp=1234567890) is not None
    assert auth_totp.verify_totp_code(rfc_secret, step_code_far, timestamp=1234567890) is None

    uri = auth_totp.build_otpauth_uri("NEXUS Support", "owner+1@acme.test", rfc_secret)
    assert uri.startswith("otpauth://totp/NEXUS%20Support:owner%2B1%40acme.test?")
    parsed_qs = parse_qs(urlparse(uri).query)
    assert parsed_qs["secret"] == [rfc_secret]
    assert parsed_qs["issuer"] == ["NEXUS Support"]
    assert parsed_qs["digits"] == ["6"]
    assert parsed_qs["period"] == ["30"]


def test_totp_secret_encryption_aad_binding(mfa_oidc_env):
    secret = auth_totp.generate_totp_secret()
    assert len(base64.b32decode(secret + ("=" * (-len(secret) % 8)))) >= 20

    ct = auth_totp.encrypt_totp_secret(
        secret,
        tenant_id="ten_aaaa1111",
        user_id="usr_1111",
        key_version=1,
    )
    assert ct.startswith("v1:")
    assert secret not in ct
    assert (
        auth_totp.decrypt_totp_secret(
            ct,
            tenant_id="ten_aaaa1111",
            user_id="usr_1111",
            key_version=1,
        )
        == secret
    )

    # Wrong tenant, wrong user, or wrong key version must fail closed.
    with pytest.raises(SecretDecryptionError):
        auth_totp.decrypt_totp_secret(
            ct,
            tenant_id="ten_bbbb2222",
            user_id="usr_1111",
            key_version=1,
        )
    with pytest.raises(SecretDecryptionError):
        auth_totp.decrypt_totp_secret(
            ct,
            tenant_id="ten_aaaa1111",
            user_id="usr_2222",
            key_version=1,
        )
    with pytest.raises(SecretDecryptionError):
        auth_totp.decrypt_totp_secret(
            ct,
            tenant_id="ten_aaaa1111",
            user_id="usr_1111",
            key_version=2,
        )


# ---------------------------------------------------------------------------
# TOTP Full E2E Lifecycle, Replay, Recovery Codes, Lockout, Disable
# ---------------------------------------------------------------------------


def test_totp_full_lifecycle_replay_recovery_lockout_and_disable(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    tenant_b = mfa_oidc_env["tenant_b"]
    password = "SuperSecurePassword!2026"
    _create_verified_user(
        tenant_a.id,
        user_id="usr_alice",
        email="alice@acme.test",
        password=password,
    )

    # Deterministic clock we can advance by 30s windows.
    clock = {"now": 1_750_000_000.0}
    monkeypatch.setattr(auth_totp.time, "time", lambda: clock["now"])

    base_url = "https://acme.example.com"
    client = TestClient(app, base_url=base_url)

    # Normal login before TOTP is enabled grants session immediately.
    login_resp = client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": password},
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["status"] == "authenticated"
    csrf_token = login_resp.json()["csrf_token"]

    # Initial MFA status is disabled.
    status_resp = client.get("/auth/mfa/status")
    assert status_resp.status_code == 200
    assert status_resp.json() == {
        "enabled": False,
        "confirmed_at": None,
        "recovery_codes_remaining": 0,
    }

    # Enroll TOTP (requires CSRF).
    no_csrf = client.post("/auth/mfa/totp/enroll")
    assert no_csrf.status_code == 403

    enroll_resp = client.post(
        "/auth/mfa/totp/enroll",
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert enroll_resp.status_code == 200
    enroll_body = enroll_resp.json()
    secret = enroll_body["secret"]
    assert enroll_body["issuer"] == "NEXUS"
    assert enroll_body["otpauth_uri"].startswith("otpauth://totp/NEXUS:")

    # Verify TOTP secret is encrypted at rest in SQLite (NEVER plaintext!).
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT secret_ciphertext, enabled FROM user_totp WHERE user_id = ?",
            ("usr_alice",),
        ).fetchone()
        assert row is not None
        assert row["enabled"] == 0
        assert row["secret_ciphertext"].startswith("v1:")
        assert secret not in row["secret_ciphertext"]

    # Confirm with wrong code fails.
    bad_confirm = client.post(
        "/auth/mfa/totp/confirm",
        json={"code": "000000"},
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert bad_confirm.status_code == 400

    # Confirm with valid TOTP code enables MFA and returns 8 recovery codes ONCE.
    confirm_code = auth_totp.generate_totp_code(secret, timestamp=clock["now"])
    confirm_resp = client.post(
        "/auth/mfa/totp/confirm",
        json={"code": confirm_code},
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert confirm_resp.status_code == 200
    confirm_body = confirm_resp.json()
    assert confirm_body["enabled"] is True
    recovery_codes = confirm_body["recovery_codes"]
    assert len(recovery_codes) == 8
    assert len(set(recovery_codes)) == 8
    for rc in recovery_codes:
        assert re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", rc)

    # Re-enrolling while enabled is rejected with 409.
    reenroll = client.post(
        "/auth/mfa/totp/enroll",
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert reenroll.status_code == 409

    # Status shows enabled and 8 remaining recovery codes, never leaking codes or secret.
    status_enabled = client.get("/auth/mfa/status").json()
    assert status_enabled["enabled"] is True
    assert status_enabled["confirmed_at"] is not None
    assert status_enabled["recovery_codes_remaining"] == 8
    assert secret not in json.dumps(status_enabled)

    # New client login requires MFA step-up and MUST NOT set a session cookie.
    fresh_client = TestClient(app, base_url=base_url)
    step1 = fresh_client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": password},
    )
    assert step1.status_code == 200
    step1_body = step1.json()
    assert step1_body["status"] == "mfa_required"
    assert step1_body["mfa_required"] is True
    challenge_token = step1_body["mfa_challenge_token"]
    assert settings.SESSION_COOKIE_NAME not in fresh_client.cookies
    assert fresh_client.get("/auth/me").status_code == 401

    # Cross-tenant MFA challenge replay on globex host must fail.
    globex_client = TestClient(app, base_url="https://globex.example.com")
    clock["now"] += 30.0
    valid_code_w1 = auth_totp.generate_totp_code(secret, timestamp=clock["now"])
    cross_tenant_verify = globex_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_token, "code": valid_code_w1},
    )
    assert cross_tenant_verify.status_code == 401

    # Verify with valid TOTP code grants full session cookie.
    verify_resp = fresh_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_token, "code": valid_code_w1},
    )
    assert verify_resp.status_code == 200
    assert verify_resp.json()["status"] == "authenticated"
    assert verify_resp.json()["mfa_method"] == "totp"
    assert settings.SESSION_COOKIE_NAME in fresh_client.cookies
    assert fresh_client.get("/auth/me").status_code == 200

    # Reusing the same challenge token is rejected.
    reuse_challenge = TestClient(app, base_url=base_url).post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_token, "code": valid_code_w1},
    )
    assert reuse_challenge.status_code == 401

    # REPLAY PROTECTION: Re-login and submit the EXACT SAME TOTP code in the same 30s window -> REJECTED!
    replay_client = TestClient(app, base_url=base_url)
    challenge_2 = replay_client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": password},
    ).json()["mfa_challenge_token"]
    replay_attempt = replay_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_2, "code": valid_code_w1},
    )
    assert replay_attempt.status_code == 401
    assert settings.SESSION_COOKIE_NAME not in replay_client.cookies

    # SINGLE-USE RECOVERY CODE: Works once and fails on reuse.
    rc_use = replay_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_2, "recovery_code": recovery_codes[0]},
    )
    assert rc_use.status_code == 200
    assert rc_use.json()["mfa_method"] == "recovery_code"
    assert client.get("/auth/mfa/status").json()["recovery_codes_remaining"] == 7

    # Attempt to reuse the exact same recovery code on a new challenge -> REJECTED.
    rc_reuse_client = TestClient(app, base_url=base_url)
    challenge_3 = rc_reuse_client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": password},
    ).json()["mfa_challenge_token"]
    rc_reuse = rc_reuse_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_3, "recovery_code": recovery_codes[0]},
    )
    assert rc_reuse.status_code == 401

    # CHALLENGE LOCKOUT AFTER 5 BAD CODES:
    # challenge_3 already had 1 bad attempt (reused recovery code); send 4 more bad codes -> total 5.
    for _ in range(4):
        bad = rc_reuse_client.post(
            "/auth/mfa/verify",
            json={"mfa_challenge_token": challenge_3, "code": "999999"},
        )
        assert bad.status_code == 401

    # 6th attempt with a fresh VALID TOTP code must be locked out with 429!
    clock["now"] += 30.0
    valid_code_w2 = auth_totp.generate_totp_code(secret, timestamp=clock["now"])
    locked_resp = rc_reuse_client.post(
        "/auth/mfa/verify",
        json={"mfa_challenge_token": challenge_3, "code": valid_code_w2},
    )
    assert locked_resp.status_code == 429
    assert settings.SESSION_COOKIE_NAME not in rc_reuse_client.cookies

    # DISABLE TOTP: requires current password AND valid TOTP/recovery code, revokes other sessions.
    bad_pw_disable = client.post(
        "/auth/mfa/totp/disable",
        json={"password": "WrongPassword!2026", "code": valid_code_w2},
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert bad_pw_disable.status_code == 401

    bad_code_disable = client.post(
        "/auth/mfa/totp/disable",
        json={"password": password, "code": "111111"},
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert bad_code_disable.status_code == 401

    # Valid disable succeeds and revokes fresh_client + replay_client sessions while keeping client alive.
    disable_resp = client.post(
        "/auth/mfa/totp/disable",
        json={"password": password, "code": valid_code_w2},
        headers=_csrf_headers(base_url, csrf_token),
    )
    assert disable_resp.status_code == 200
    disable_body = disable_resp.json()
    assert disable_body["enabled"] is False
    assert disable_body["revoked_other_sessions"] >= 2

    # Current session stays valid; other sessions were revoked.
    assert client.get("/auth/me").status_code == 200
    assert fresh_client.get("/auth/me").status_code == 401
    assert replay_client.get("/auth/me").status_code == 401

    # Normal login now succeeds directly without MFA challenge.
    normal_client = TestClient(app, base_url=base_url)
    normal_login = normal_client.post(
        "/auth/login",
        json={"email": "alice@acme.test", "password": password},
    )
    assert normal_login.status_code == 200
    assert normal_login.json()["status"] == "authenticated"
    assert settings.SESSION_COOKIE_NAME in normal_client.cookies

    # Verify audit_log captured all TOTP/MFA events without leaking secrets or codes.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ?",
            (tenant_a.id,),
        ).fetchall()
    actions = {r["action"] for r in audit_rows}
    assert {
        "auth.totp_enrolled",
        "auth.totp_confirmed",
        "auth.mfa_verified",
        "auth.mfa_failed",
        "auth.totp_disabled",
    }.issubset(actions)
    serialized_details = " ".join(r["detail_json"] for r in audit_rows)
    assert secret not in serialized_details
    for rc in recovery_codes:
        assert rc not in serialized_details


def test_totp_atomic_replay_and_expired_challenge(mfa_oidc_env):
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_concurrent",
        email="concurrent@acme.test",
    )

    base_ts = 1_760_000_000.0
    enrollment = auth_totp.enroll_totp(tenant_a.id, "usr_concurrent", "concurrent@acme.test")
    confirm_code = auth_totp.generate_totp_code(enrollment.secret, timestamp=base_ts)
    auth_totp.confirm_totp_enrollment(tenant_a.id, "usr_concurrent", confirm_code, timestamp=base_ts)

    # Concurrent verification of the same TOTP code in the next step: only 1 thread may win!
    next_ts = base_ts + 30.0
    next_code = auth_totp.generate_totp_code(enrollment.secret, timestamp=next_ts)

    def _try_verify(_):
        return auth_totp.verify_user_mfa_code(
            tenant_a.id,
            "usr_concurrent",
            code=next_code,
            timestamp=next_ts,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_try_verify, range(6)))

    assert results.count("totp") == 1
    assert results.count(None) == 5

    # Expired challenge must be rejected even with a valid code.
    challenge = auth_totp.create_mfa_challenge(tenant_a.id, "usr_concurrent", ttl_seconds=60)
    expired_str = format_utc(utc_now() - timedelta(seconds=5))
    with get_control_session(immediate=True) as conn:
        conn.execute(
            "UPDATE mfa_challenges SET expires_at = ? WHERE id = ?",
            (expired_str, challenge.challenge_id),
        )
    future_ts = next_ts + 30.0
    future_code = auth_totp.generate_totp_code(enrollment.secret, timestamp=future_ts)
    res = auth_totp.consume_mfa_challenge(
        challenge.raw_token,
        expected_tenant_id=tenant_a.id,
        code=future_code,
        timestamp=future_ts,
    )
    assert res.ok is False
    assert res.reason == "expired"


# ---------------------------------------------------------------------------
# Google & Microsoft OIDC SSO Tests
# ---------------------------------------------------------------------------


def _make_oidc_mock_transport(
    *,
    token_url: str,
    jwks_url: str,
    jwk: dict,
    id_token_factory,
    captured_token_forms: list[dict[str, list[str]]] | None = None,
    jwks_status: int = 200,
    jwks_raw_bytes: bytes | None = None,
    token_status: int = 200,
    redirect_location: str | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if redirect_location is not None and url == token_url:
            return httpx.Response(302, headers={"Location": redirect_location})
        if url == token_url:
            form = parse_qs(request.content.decode("utf-8"))
            if captured_token_forms is not None:
                captured_token_forms.append(form)
            if token_status != 200:
                return httpx.Response(token_status, json={"error": "invalid_grant"})
            id_token = id_token_factory(form)
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-oidc-access-token",
                    "token_type": "Bearer",
                    "id_token": id_token,
                },
            )
        if url == jwks_url:
            if jwks_raw_bytes is not None:
                return httpx.Response(jwks_status, content=jwks_raw_bytes)
            return httpx.Response(jwks_status, json={"keys": [jwk]})
        return httpx.Response(404, json={"error": "unexpected_url", "url": url})

    return httpx.MockTransport(handler)


def test_oidc_providers_listing(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    client = TestClient(app, base_url="https://acme.example.com")

    resp = client.get("/auth/oidc/providers")
    assert resp.status_code == 200
    assert resp.json() == {"enabled": True, "providers": ["google", "microsoft"]}

    monkeypatch.setattr(settings, "OIDC_ENABLED", False)
    disabled_resp = client.get("/auth/oidc/providers")
    assert disabled_resp.status_code == 200
    assert disabled_resp.json() == {"enabled": False, "providers": []}

    assert client.get("/auth/oidc/google/start").status_code == 503


def test_google_oidc_full_pkce_flow_linking_and_mfa_step_up(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_google_1",
        email="sso-user@acme.test",
        role="member",
    )

    priv_key, jwk = _generate_rsa_jwk_pair(kid="google-kid-1")
    captured_forms: list[dict[str, list[str]]] = []
    expected_nonce_holder: dict[str, str] = {}

    def build_id_token(_form):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "sub": "google-sub-12345",
            "aud": settings.OIDC_GOOGLE_CLIENT_ID,
            "azp": settings.OIDC_GOOGLE_CLIENT_ID,
            "email": "sso-user@acme.test",
            "email_verified": True,
            "nonce": expected_nonce_holder["nonce"],
            "iat": now,
            "exp": now + 300,
        }
        return _sign_rs256_jwt(priv_key, claims, kid="google-kid-1")

    transport = _make_oidc_mock_transport(
        token_url="https://oauth2.googleapis.com/token",
        jwks_url="https://www.googleapis.com/oauth2/v3/certs",
        jwk=jwk,
        id_token_factory=build_id_token,
        captured_token_forms=captured_forms,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)

    client = TestClient(app, base_url="https://acme.example.com")

    # 1. Start OIDC flow with redirect=true returns 302 and sets HttpOnly Secure SameSite=Lax cookie.
    redir_resp = client.get("/auth/oidc/google/start?redirect=true", follow_redirects=False)
    assert redir_resp.status_code == 302
    assert redir_resp.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    set_cookie_hdr = redir_resp.headers.get("set-cookie", "")
    assert auth_oidc.OIDC_FLOW_COOKIE_NAME in set_cookie_hdr
    assert "httponly" in set_cookie_hdr.lower()
    assert "secure" in set_cookie_hdr.lower()
    assert "samesite=lax" in set_cookie_hdr.lower()

    # 2. Start OIDC flow JSON response and extract state/nonce/challenge.
    start_resp = client.get("/auth/oidc/google/start")
    assert start_resp.status_code == 200
    start_body = start_resp.json()
    auth_url = urlparse(start_body["authorization_url"])
    qs = parse_qs(auth_url.query)
    state = start_body["state"]
    assert qs["state"] == [state]
    assert qs["code_challenge_method"] == ["S256"]
    code_challenge = qs["code_challenge"][0]
    expected_nonce_holder["nonce"] = qs["nonce"][0]

    # 3. Complete callback -> verifies PKCE, RS256 JWKS, links identity, grants session.
    cb_resp = client.get(
        f"/auth/oidc/google/callback?code=auth-code-xyz&state={state}"
    )
    assert cb_resp.status_code == 200, cb_resp.text
    cb_body = cb_resp.json()
    assert cb_body["status"] == "authenticated"
    assert cb_body["provider"] == "google"
    assert cb_body["user"]["id"] == "usr_google_1"
    assert settings.SESSION_COOKIE_NAME in client.cookies

    # Verify PKCE verifier sent to token endpoint matches the S256 code_challenge!
    assert len(captured_forms) == 1
    sent_verifier = captured_forms[0]["code_verifier"][0]
    expected_challenge = _b64url(hashlib.sha256(sent_verifier.encode("ascii")).digest())
    assert expected_challenge == code_challenge

    # Flow cookie was cleared on callback.
    assert auth_oidc.OIDC_FLOW_COOKIE_NAME not in client.cookies
    assert client.get("/auth/me").status_code == 200

    # Verify user_oidc_identities row created and audit events written.
    with get_control_session() as conn:
        link_rows = conn.execute(
            "SELECT provider, subject, email FROM user_oidc_identities WHERE user_id = ?",
            ("usr_google_1",),
        ).fetchall()
        assert len(link_rows) == 1
        assert link_rows[0]["provider"] == "google"
        assert link_rows[0]["subject"] == "google-sub-12345"

        audit_actions = {
            r["action"]
            for r in conn.execute(
                "SELECT action FROM audit_log WHERE tenant_id = ?",
                (tenant_a.id,),
            ).fetchall()
        }
        assert {"auth.oidc_identity_linked", "auth.oidc_login_succeeded"}.issubset(audit_actions)

    # 4. Enable TOTP on the user -> OIDC login MUST now require MFA step-up!
    base_ts = time.time() - 60.0
    enrollment = auth_totp.enroll_totp(tenant_a.id, "usr_google_1", "sso-user@acme.test")
    confirm_code = auth_totp.generate_totp_code(enrollment.secret, timestamp=base_ts)
    auth_totp.confirm_totp_enrollment(tenant_a.id, "usr_google_1", confirm_code, timestamp=base_ts)

    mfa_oidc_client = TestClient(app, base_url="https://acme.example.com")
    start2 = mfa_oidc_client.get("/auth/oidc/google/start").json()
    qs2 = parse_qs(urlparse(start2["authorization_url"]).query)
    expected_nonce_holder["nonce"] = qs2["nonce"][0]

    cb2 = mfa_oidc_client.get(
        f"/auth/oidc/google/callback?code=auth-code-2&state={start2['state']}"
    )
    assert cb2.status_code == 200
    cb2_body = cb2.json()
    assert cb2_body["status"] == "mfa_required"
    assert cb2_body["mfa_required"] is True
    assert settings.SESSION_COOKIE_NAME not in mfa_oidc_client.cookies

    totp_now = auth_totp.generate_totp_code(enrollment.secret, timestamp=time.time())
    mfa_done = mfa_oidc_client.post(
        "/auth/mfa/verify",
        json={
            "mfa_challenge_token": cb2_body["mfa_challenge_token"],
            "code": totp_now,
        },
    )
    assert mfa_done.status_code == 200
    assert mfa_done.json()["status"] == "authenticated"
    assert mfa_oidc_client.get("/auth/me").status_code == 200


def test_microsoft_oidc_common_tenant_and_specific_tenant_flows(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_ms_1",
        email="ms-user@acme.test",
    )

    priv_key, jwk = _generate_rsa_jwk_pair(kid="ms-kid-1")
    ms_tid = "11111111-2222-3333-4444-555555555555"
    expected_nonce_holder: dict[str, str] = {}

    def build_ms_token(_form):
        now = int(time.time())
        # Microsoft v2.0 common tenant uses tid substitution in iss and xms_edov=1.
        claims = {
            "iss": f"https://login.microsoftonline.com/{ms_tid}/v2.0",
            "tid": ms_tid,
            "sub": "ms-sub-99999",
            "aud": settings.OIDC_MICROSOFT_CLIENT_ID,
            "email": "ms-user@acme.test",
            "xms_edov": 1,
            "nonce": expected_nonce_holder["nonce"],
            "iat": now,
            "exp": now + 300,
        }
        return _sign_rs256_jwt(priv_key, claims, kid="ms-kid-1")

    transport = _make_oidc_mock_transport(
        token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
        jwks_url="https://login.microsoftonline.com/common/discovery/v2.0/keys",
        jwk=jwk,
        id_token_factory=build_ms_token,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)

    client = TestClient(app, base_url="https://acme.example.com")
    start = client.get("/auth/oidc/microsoft/start").json()
    qs = parse_qs(urlparse(start["authorization_url"]).query)
    assert qs["response_mode"] == ["query"]
    expected_nonce_holder["nonce"] = qs["nonce"][0]

    cb = client.get(f"/auth/oidc/microsoft/callback?code=ms-code&state={start['state']}")
    assert cb.status_code == 200, cb.text
    assert cb.json()["status"] == "authenticated"
    assert cb.json()["provider"] == "microsoft"
    assert client.get("/auth/me").status_code == 200


@pytest.mark.parametrize(
    "tamper_mode,expected_status",
    [
        ("alg_none", 401),
        ("alg_hs256", 401),
        ("bad_signature", 401),
        ("wrong_aud", 401),
        ("multi_aud_missing_azp", 401),
        ("wrong_iss", 401),
        ("expired_exp", 401),
        ("wrong_nonce", 401),
        ("unverified_idp_email", 401),
        ("oversized_jwks", 401),
        ("redirect_token_endpoint", 401),
    ],
)
def test_oidc_rejects_malicious_tokens_and_responses(
    mfa_oidc_env,
    monkeypatch,
    tamper_mode,
    expected_status,
):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_target",
        email="target@acme.test",
    )

    priv_key, jwk = _generate_rsa_jwk_pair(kid="sec-kid-1")
    wrong_priv_key, _ = _generate_rsa_jwk_pair(kid="sec-kid-1")
    nonce_holder: dict[str, str] = {}

    def build_token(_form):
        now = int(time.time())
        claims: dict = {
            "iss": "https://accounts.google.com",
            "sub": "sub-attacker",
            "aud": settings.OIDC_GOOGLE_CLIENT_ID,
            "email": "target@acme.test",
            "email_verified": True,
            "nonce": nonce_holder["nonce"],
            "iat": now,
            "exp": now + 300,
        }
        if tamper_mode == "alg_none":
            hdr = _b64url(json.dumps({"alg": "none", "typ": "JWT", "kid": "sec-kid-1"}).encode())
            pld = _b64url(json.dumps(claims).encode())
            return f"{hdr}.{pld}."
        if tamper_mode == "alg_hs256":
            hdr = _b64url(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "sec-kid-1"}).encode())
            pld = _b64url(json.dumps(claims).encode())
            return f"{hdr}.{pld}.{_b64url(b'forged-hmac')}"
        if tamper_mode == "bad_signature":
            return _sign_rs256_jwt(wrong_priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "wrong_aud":
            claims["aud"] = "different-client-id"
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "multi_aud_missing_azp":
            claims["aud"] = [settings.OIDC_GOOGLE_CLIENT_ID, "other-client"]
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "wrong_iss":
            claims["iss"] = "https://evil.example.net"
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "expired_exp":
            claims["iat"] = now - 600
            claims["exp"] = now - 120
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "wrong_nonce":
            claims["nonce"] = "wrong-nonce-value"
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        if tamper_mode == "unverified_idp_email":
            claims["email_verified"] = False
            return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")
        return _sign_rs256_jwt(priv_key, claims, kid="sec-kid-1")

    transport = _make_oidc_mock_transport(
        token_url="https://oauth2.googleapis.com/token",
        jwks_url="https://www.googleapis.com/oauth2/v3/certs",
        jwk=jwk,
        id_token_factory=build_token,
        jwks_raw_bytes=(b"{" + (b" " * 70_000) + b"}") if tamper_mode == "oversized_jwks" else None,
        redirect_location="https://evil.example.net/steal" if tamper_mode == "redirect_token_endpoint" else None,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)

    client = TestClient(app, base_url="https://acme.example.com")
    start = client.get("/auth/oidc/google/start").json()
    qs = parse_qs(urlparse(start["authorization_url"]).query)
    nonce_holder["nonce"] = qs["nonce"][0]

    cb = client.get(f"/auth/oidc/google/callback?code=code-1&state={start['state']}")
    assert cb.status_code == expected_status, cb.text
    assert settings.SESSION_COOKIE_NAME not in client.cookies
    assert auth_oidc.OIDC_FLOW_COOKIE_NAME not in client.cookies


def test_oidc_rejects_state_mismatch_cross_tenant_cookie_unverified_local_and_unknown_user(
    mfa_oidc_env,
    monkeypatch,
):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    tenant_b = mfa_oidc_env["tenant_b"]

    # Create an unverified user in tenant A and a verified user ONLY in tenant B.
    _create_verified_user(
        tenant_a.id,
        user_id="usr_unverified_a",
        email="unverified@acme.test",
        verified=False,
    )
    _create_verified_user(
        tenant_b.id,
        user_id="usr_only_b",
        email="only-in-globex@globex.test",
        verified=True,
    )

    priv_key, jwk = _generate_rsa_jwk_pair(kid="policy-kid-1")
    token_email = {"email": "unverified@acme.test", "nonce": ""}

    def build_token(_form):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "sub": f"sub-{token_email['email']}",
            "aud": settings.OIDC_GOOGLE_CLIENT_ID,
            "email": token_email["email"],
            "email_verified": True,
            "nonce": token_email["nonce"],
            "iat": now,
            "exp": now + 300,
        }
        return _sign_rs256_jwt(priv_key, claims, kid="policy-kid-1")

    transport = _make_oidc_mock_transport(
        token_url="https://oauth2.googleapis.com/token",
        jwks_url="https://www.googleapis.com/oauth2/v3/certs",
        jwk=jwk,
        id_token_factory=build_token,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)

    acme_client = TestClient(app, base_url="https://acme.example.com")
    globex_client = TestClient(app, base_url="https://globex.example.com")

    # 1. Mismatched state parameter -> rejected (400).
    start1 = acme_client.get("/auth/oidc/google/start").json()
    bad_state = acme_client.get("/auth/oidc/google/callback?code=abc&state=forged-state")
    assert bad_state.status_code == 400

    # 2. Cross-tenant flow cookie: flow started on acme replayed on globex -> rejected (400).
    start2 = acme_client.get("/auth/oidc/google/start").json()
    acme_flow_cookie = acme_client.cookies.get(auth_oidc.OIDC_FLOW_COOKIE_NAME)
    assert acme_flow_cookie is not None
    globex_client.cookies.set(auth_oidc.OIDC_FLOW_COOKIE_NAME, acme_flow_cookie)
    cross_tenant_cb = globex_client.get(
        f"/auth/oidc/google/callback?code=abc&state={start2['state']}"
    )
    assert cross_tenant_cb.status_code == 400
    assert settings.SESSION_COOKIE_NAME not in globex_client.cookies

    # 3. Unverified local user cannot be auto-linked via OIDC (prevents pre-hijacking) -> 403.
    token_email["email"] = "unverified@acme.test"
    start3 = acme_client.get("/auth/oidc/google/start").json()
    token_email["nonce"] = parse_qs(urlparse(start3["authorization_url"]).query)["nonce"][0]
    unverified_cb = acme_client.get(
        f"/auth/oidc/google/callback?code=abc&state={start3['state']}"
    )
    assert unverified_cb.status_code == 403
    assert settings.SESSION_COOKIE_NAME not in acme_client.cookies

    # 4. Unknown user in tenant A (even though email exists in tenant B!) -> 403.
    token_email["email"] = "only-in-globex@globex.test"
    start4 = acme_client.get("/auth/oidc/google/start").json()
    token_email["nonce"] = parse_qs(urlparse(start4["authorization_url"]).query)["nonce"][0]
    unknown_cb = acme_client.get(
        f"/auth/oidc/google/callback?code=abc&state={start4['state']}"
    )
    assert unknown_cb.status_code == 403
    assert "No account exists in this workspace" in unknown_cb.json()["detail"]
    assert settings.SESSION_COOKIE_NAME not in acme_client.cookies

    # Confirm failure audit events were persisted.
    with get_control_session() as conn:
        fail_rows = conn.execute(
            "SELECT detail_json FROM audit_log WHERE tenant_id = ? AND action = 'auth.oidc_login_failed'",
            (tenant_a.id,),
        ).fetchall()
    reasons = {json.loads(r["detail_json"]).get("reason") for r in fail_rows}
    assert {"state_mismatch", "local_email_unverified", "user_not_found"}.issubset(reasons)


def test_microsoft_oidc_rejects_missing_or_false_email_verification(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_ms_check",
        email="mscheck@acme.test",
    )

    priv_key, jwk = _generate_rsa_jwk_pair(kid="ms-unv-1")
    ms_tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    case_cfg: dict = {"nonce": "", "extra": {}}

    def build_token(_form):
        now = int(time.time())
        claims = {
            "iss": f"https://login.microsoftonline.com/{ms_tid}/v2.0",
            "tid": ms_tid,
            "sub": "ms-sub-unv",
            "aud": settings.OIDC_MICROSOFT_CLIENT_ID,
            "email": "mscheck@acme.test",
            "nonce": case_cfg["nonce"],
            "iat": now,
            "exp": now + 300,
            **case_cfg["extra"],
        }
        return _sign_rs256_jwt(priv_key, claims, kid="ms-unv-1")

    transport = _make_oidc_mock_transport(
        token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
        jwks_url="https://login.microsoftonline.com/common/discovery/v2.0/keys",
        jwk=jwk,
        id_token_factory=build_token,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)
    client = TestClient(app, base_url="https://acme.example.com")

    # Neither email_verified nor xms_edov -> rejected (401).
    case_cfg["extra"] = {}
    start1 = client.get("/auth/oidc/microsoft/start").json()
    case_cfg["nonce"] = parse_qs(urlparse(start1["authorization_url"]).query)["nonce"][0]
    assert client.get(f"/auth/oidc/microsoft/callback?code=c1&state={start1['state']}").status_code == 401

    # Explicit email_verified=False even with xms_edov=1 -> rejected (401).
    case_cfg["extra"] = {"email_verified": False, "xms_edov": 1}
    start2 = client.get("/auth/oidc/microsoft/start").json()
    case_cfg["nonce"] = parse_qs(urlparse(start2["authorization_url"]).query)["nonce"][0]
    assert client.get(f"/auth/oidc/microsoft/callback?code=c2&state={start2['state']}").status_code == 401


def test_microsoft_oidc_specific_tenant_enforces_exact_issuer(mfa_oidc_env, monkeypatch):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    _create_verified_user(
        tenant_a.id,
        user_id="usr_ms_single",
        email="single@acme.test",
    )

    allowed_tid = "12345678-1234-1234-1234-1234567890ab"
    other_tid = "99999999-1234-1234-1234-1234567890ab"
    monkeypatch.setattr(settings, "OIDC_MICROSOFT_TENANT", allowed_tid)

    priv_key, jwk = _generate_rsa_jwk_pair(kid="ms-single-1")
    token_cfg: dict = {"nonce": "", "tid": other_tid}

    def build_token(_form):
        now = int(time.time())
        tid = token_cfg["tid"]
        claims = {
            "iss": f"https://login.microsoftonline.com/{tid}/v2.0",
            "tid": tid,
            "sub": "ms-sub-single",
            "aud": settings.OIDC_MICROSOFT_CLIENT_ID,
            "email": "single@acme.test",
            "email_verified": True,
            "nonce": token_cfg["nonce"],
            "iat": now,
            "exp": now + 300,
        }
        return _sign_rs256_jwt(priv_key, claims, kid="ms-single-1")

    transport = _make_oidc_mock_transport(
        token_url=f"https://login.microsoftonline.com/{allowed_tid}/oauth2/v2.0/token",
        jwks_url=f"https://login.microsoftonline.com/{allowed_tid}/discovery/v2.0/keys",
        jwk=jwk,
        id_token_factory=build_token,
    )
    monkeypatch.setattr(auth_oidc, "_http_transport", transport)
    client = TestClient(app, base_url="https://acme.example.com")

    # Wrong tenant issuer rejected even when signed by valid JWKS.
    token_cfg["tid"] = other_tid
    start1 = client.get("/auth/oidc/microsoft/start").json()
    token_cfg["nonce"] = parse_qs(urlparse(start1["authorization_url"]).query)["nonce"][0]
    assert client.get(f"/auth/oidc/microsoft/callback?code=c1&state={start1['state']}").status_code == 401

    # Matching tenant issuer succeeds.
    token_cfg["tid"] = allowed_tid
    start2 = client.get("/auth/oidc/microsoft/start").json()
    token_cfg["nonce"] = parse_qs(urlparse(start2["authorization_url"]).query)["nonce"][0]
    ok_resp = client.get(f"/auth/oidc/microsoft/callback?code=c2&state={start2['state']}")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "authenticated"


def test_totp_disable_with_recovery_code(mfa_oidc_env):
    app = mfa_oidc_env["app"]
    tenant_a = mfa_oidc_env["tenant_a"]
    password = "DisableWithRecoveryPassword!2026"
    _create_verified_user(
        tenant_a.id,
        user_id="usr_rec_disable",
        email="recdisable@acme.test",
        password=password,
    )

    base_url = "https://acme.example.com"
    client = TestClient(app, base_url=base_url)
    csrf = client.post(
        "/auth/login",
        json={"email": "recdisable@acme.test", "password": password},
    ).json()["csrf_token"]

    secret = client.post(
        "/auth/mfa/totp/enroll",
        headers=_csrf_headers(base_url, csrf),
    ).json()["secret"]
    code = auth_totp.generate_totp_code(secret, timestamp=time.time())
    recovery_codes = client.post(
        "/auth/mfa/totp/confirm",
        json={"code": code},
        headers=_csrf_headers(base_url, csrf),
    ).json()["recovery_codes"]

    disable_resp = client.post(
        "/auth/mfa/totp/disable",
        json={"password": password, "recovery_code": recovery_codes[0]},
        headers=_csrf_headers(base_url, csrf),
    )
    assert disable_resp.status_code == 200
    assert disable_resp.json()["enabled"] is False
    assert disable_resp.json()["method"] == "recovery_code"

