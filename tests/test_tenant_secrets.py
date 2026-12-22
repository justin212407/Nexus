"""Tests for encrypted per-tenant secrets, master key controls, and onboarding API."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from api import onboarding as onboarding_api
from auth import email as auth_email
from auth import turnstile as auth_turnstile
from auth.rate_limit import reset_auth_rate_limits
from config import settings
from db.control import get_control_session
from db.session import init_db
from main import create_app
from tenants.secrets import (
    SUPPORTED_SECRET_PROVIDERS,
    InvalidSecretProviderError,
    InvalidTenantSettingsError,
    SecretDecryptionError,
    SecretMasterKeyError,
    decrypt_secret,
    delete_tenant_secret,
    encrypt_secret,
    get_tenant_provider_settings,
    get_tenant_secret,
    list_tenant_secrets,
    load_master_key,
    redact_secret_value,
    save_tenant_secret,
    update_tenant_provider_settings,
)
from tenants.service import create_tenant


def _extract_token_from_email(message: auth_email.EmailMessage) -> str:
    match = re.search(r"https?://\S+", message.text_body)
    assert match is not None
    parsed = urlparse(match.group(0))
    tokens = parse_qs(parsed.query).get("token")
    assert tokens and tokens[0]
    return tokens[0]


@pytest.fixture
def secret_env(monkeypatch, tmp_path):
    """Isolated multi-tenant test environment with a 0600 base64 master key."""
    reset_auth_rate_limits()
    auth_email.clear_outbox()
    monkeypatch.setattr(auth_email, "_http_transport", None)
    monkeypatch.setattr(auth_turnstile, "_http_transport", None)
    monkeypatch.setattr(onboarding_api, "_http_transport", None)

    master_key_bytes = os.urandom(32)
    master_key_b64 = base64.b64encode(master_key_bytes).decode("ascii")
    master_key_path = tmp_path / "master.key"
    master_key_path.write_text(f"{master_key_b64}\n", encoding="utf-8")
    os.chmod(master_key_path, 0o600)

    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/secrets_control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "secrets_tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(master_key_path))
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,*.example.com,testserver",
    )
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "SIGNUP_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@example.com")
    monkeypatch.setattr(settings, "TURNSTILE_ENABLED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 100)
    init_db()

    app = create_app()
    yield {
        "app": app,
        "tmp_path": tmp_path,
        "master_key_path": master_key_path,
        "master_key_b64": master_key_b64,
        "master_key_bytes": master_key_bytes,
    }

    reset_auth_rate_limits()
    auth_email.clear_outbox()


def _create_authenticated_tenant_client(
    app,
    *,
    slug: str,
    display_name: str,
    email: str,
    password: str = "CorrectHorseBatteryStaple99!",
) -> tuple[TestClient, str, str]:
    """Sign up, verify, and log in a tenant user; returns (client, tenant_id, csrf_token)."""
    apex = TestClient(app, base_url="https://example.com")
    signup_resp = apex.post(
        "/auth/signup",
        json={
            "display_name": display_name,
            "slug": slug,
            "email": email,
            "password": password,
        },
    )
    assert signup_resp.status_code == 201, signup_resp.text
    tenant_id = signup_resp.json()["tenant_id"]

    verify_token = _extract_token_from_email(auth_email.get_outbox()[-1])
    client = TestClient(app, base_url=f"https://{slug}.example.com")
    verify_resp = client.post("/auth/verify-email", json={"token": verify_token})
    assert verify_resp.status_code == 200, verify_resp.text

    login_resp = client.post(
        "/auth/login",
        json={"email": email, "password": password},
    )
    assert login_resp.status_code == 200, login_resp.text
    csrf_token = login_resp.json()["csrf_token"]
    return client, tenant_id, csrf_token


def _csrf_headers(slug: str, csrf_token: str) -> dict[str, str]:
    return {
        "Origin": f"https://{slug}.example.com",
        "X-CSRF-Token": csrf_token,
    }


def test_encryption_roundtrip_all_providers_and_ciphertext_opaque_in_sqlite(secret_env):
    tenant, _ = create_tenant("alpha", "Alpha Inc")
    provider_values = {
        "llm": "sk-ant-api03-supersecret-llm-value-991",
        "intercom": "dG9rOmludGVyY29tLXNlY3JldC0xMjM0NTY=",
        "sentry": "sntrys_supersecret_sentry_token_778",
        "github": "github_pat_11ABCDEF_secret_github_token_554",
        "intercom_webhook": "whsec_very_long_intercom_hmac_signing_key_889",
        "slack": "slack-bot-test-token-1234567890-roundtrip",
    }
    assert set(provider_values.keys()) == set(SUPPORTED_SECRET_PROVIDERS)

    for provider, plaintext in provider_values.items():
        meta = save_tenant_secret(tenant.id, provider, plaintext)
        assert meta.tenant_id == tenant.id
        assert meta.provider == provider
        assert meta.key_version == 1
        assert meta.configured is True
        assert plaintext not in json.dumps(meta.to_dict())

        # Encrypting the same plaintext twice uses a fresh random 96-bit nonce.
        ct1 = encrypt_secret(plaintext, tenant_id=tenant.id, provider=provider, key_version=1)
        ct2 = encrypt_secret(plaintext, tenant_id=tenant.id, provider=provider, key_version=1)
        assert ct1 != ct2
        assert ct1.startswith("v1:")
        assert plaintext not in ct1

    # Inspect raw SQLite rows: ciphertext must NEVER contain plaintext.
    with get_control_session() as conn:
        rows = conn.execute(
            "SELECT provider, ciphertext, key_version FROM tenant_secrets WHERE tenant_id = ?",
            (tenant.id,),
        ).fetchall()
    assert len(rows) == len(provider_values)
    for row in rows:
        provider = row["provider"]
        ciphertext = row["ciphertext"]
        assert ciphertext.startswith("v1:")
        assert provider_values[provider] not in ciphertext
        assert secret_env["master_key_b64"] not in ciphertext
        assert row["key_version"] == 1

    # Decrypting via get_tenant_secret returns exact original secrets.
    for provider, expected in provider_values.items():
        assert get_tenant_secret(tenant.id, provider) == expected

    # list_tenant_secrets returns metadata only, never ciphertext or plaintext.
    listed = list_tenant_secrets(tenant.id)
    assert len(listed) == len(provider_values)
    serialized = json.dumps([item.to_dict() for item in listed])
    for plaintext in provider_values.values():
        assert plaintext not in serialized
    assert "v1:" not in serialized


def test_cross_tenant_and_cross_provider_aad_tamper_fails_closed(secret_env):
    tenant_a, _ = create_tenant("tenant-a", "Tenant A")
    tenant_b, _ = create_tenant("tenant-b", "Tenant B")
    secret_a = "sk-ant-tenant-a-only-secret-value-001"
    save_tenant_secret(tenant_a.id, "llm", secret_a)

    with get_control_session() as conn:
        row_a = conn.execute(
            "SELECT ciphertext, key_version FROM tenant_secrets WHERE tenant_id = ? AND provider = 'llm'",
            (tenant_a.id,),
        ).fetchone()
    assert row_a is not None
    ct_a = row_a["ciphertext"]

    # Copy Tenant A's ciphertext row verbatim into Tenant B's tenant_secrets table.
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO tenant_secrets
               (id, tenant_id, provider, ciphertext, key_version)
               VALUES ('sec_tamper_copy', ?, 'llm', ?, ?)""",
            (tenant_b.id, ct_a, row_a["key_version"]),
        )

    # Decryption MUST fail closed due to AAD tenant_id binding.
    with pytest.raises(SecretDecryptionError):
        get_tenant_secret(tenant_b.id, "llm")

    # Swapping provider in AAD MUST also fail closed.
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(ct_a, tenant_id=tenant_a.id, provider="github", key_version=1)

    # Swapping key_version in AAD MUST also fail closed.
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(ct_a, tenant_id=tenant_a.id, provider="llm", key_version=2)

    # Bit-flipping ciphertext body MUST fail closed.
    raw_b64 = ct_a[len("v1:") :]
    decoded = bytearray(base64.urlsafe_b64decode(raw_b64 + "=" * (-len(raw_b64) % 4)))
    decoded[-1] ^= 0xFF
    tampered_ct = "v1:" + base64.urlsafe_b64encode(bytes(decoded)).decode("ascii")
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(tampered_ct, tenant_id=tenant_a.id, provider="llm", key_version=1)


def test_master_key_formats_permissions_and_fail_closed_behavior(secret_env, monkeypatch):
    tmp_path = secret_env["tmp_path"]

    # 1. Raw 32-byte binary key.
    raw_key = os.urandom(32)
    raw_path = tmp_path / "raw.key"
    raw_path.write_bytes(raw_key)
    os.chmod(raw_path, 0o600)
    assert load_master_key(raw_path) == raw_key

    # 2. 64-char hex key (openssl rand -hex 32).
    hex_key = os.urandom(32)
    hex_path = tmp_path / "hex.key"
    hex_path.write_text(f"{hex_key.hex()}\n", encoding="utf-8")
    os.chmod(hex_path, 0o600)
    assert load_master_key(hex_path) == hex_key

    # 3. Standard base64 key (openssl rand -base64 32).
    b64_key = os.urandom(32)
    b64_path = tmp_path / "b64.key"
    b64_path.write_text(f"{base64.b64encode(b64_key).decode('ascii')}\n", encoding="utf-8")
    os.chmod(b64_path, 0o600)
    assert load_master_key(b64_path) == b64_key

    # 4. URL-safe base64 key.
    url_key = os.urandom(32)
    url_path = tmp_path / "url.key"
    url_path.write_text(
        base64.urlsafe_b64encode(url_key).decode("ascii").rstrip("="),
        encoding="utf-8",
    )
    os.chmod(url_path, 0o600)
    assert load_master_key(url_path) == url_key

    # 5. Missing file fails closed.
    missing_path = tmp_path / "does_not_exist.key"
    with pytest.raises(SecretMasterKeyError):
        load_master_key(missing_path)

    # 6. Empty file fails closed.
    empty_path = tmp_path / "empty.key"
    empty_path.write_text("", encoding="utf-8")
    os.chmod(empty_path, 0o600)
    with pytest.raises(SecretMasterKeyError):
        load_master_key(empty_path)

    # 7. Invalid/short key fails closed without echoing key bytes.
    bad_material = "too-short-secret-key-material"
    bad_path = tmp_path / "bad.key"
    bad_path.write_text(bad_material, encoding="utf-8")
    os.chmod(bad_path, 0o600)
    with pytest.raises(SecretMasterKeyError) as exc_info:
        load_master_key(bad_path)
    assert bad_material not in str(exc_info.value)

    # 8. Loose permissions (0644) fail closed when enforcement is enabled.
    loose_path = tmp_path / "loose.key"
    loose_path.write_text(
        base64.b64encode(os.urandom(32)).decode("ascii"),
        encoding="utf-8",
    )
    os.chmod(loose_path, 0o644)
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)
    with pytest.raises(SecretMasterKeyError, match="0600"):
        load_master_key(loose_path)

    # 9. Wrong master key fails closed during decryption.
    tenant, _ = create_tenant("wrongkey", "Wrong Key Co")
    secret_val = "sk-ant-wrong-key-test-123456"
    save_tenant_secret(tenant.id, "llm", secret_val)

    wrong_key = base64.b64encode(os.urandom(32)).decode("ascii")
    wrong_key_path = tmp_path / "wrong.key"
    wrong_key_path.write_text(f"{wrong_key}\n", encoding="utf-8")
    os.chmod(wrong_key_path, 0o600)
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(wrong_key_path))

    with pytest.raises(SecretDecryptionError) as dec_err:
        get_tenant_secret(tenant.id, "llm")
    assert secret_val not in str(dec_err.value)
    assert wrong_key not in str(dec_err.value)


def test_api_returns_503_when_master_key_missing_or_loose(secret_env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    app = secret_env["app"]
    client, _tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="failclosed",
        display_name="Fail Closed Inc",
        email="owner@failclosed.test",
    )

    # Missing master key -> 503.
    monkeypatch.setattr(
        settings,
        "NEXUS_MASTER_KEY_FILE",
        str(secret_env["tmp_path"] / "missing_master.key"),
    )
    webhook_secret = "whsec_fail_closed_missing_master_key_999"
    resp = client.put(
        "/onboarding/secrets/intercom_webhook",
        json={"secret": webhook_secret},
        headers=_csrf_headers("failclosed", csrf_token),
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Secret encryption service unavailable"
    assert webhook_secret not in resp.text
    assert webhook_secret not in caplog.text

    # Loose permissions (0644) -> 503.
    os.chmod(secret_env["master_key_path"], 0o644)
    monkeypatch.setattr(
        settings,
        "NEXUS_MASTER_KEY_FILE",
        str(secret_env["master_key_path"]),
    )
    resp_perm = client.put(
        "/onboarding/secrets/intercom_webhook",
        json={"secret": webhook_secret},
        headers=_csrf_headers("failclosed", csrf_token),
    )
    assert resp_perm.status_code == 503
    assert resp_perm.json()["detail"] == "Secret encryption service unavailable"
    assert secret_env["master_key_b64"] not in resp_perm.text
    assert secret_env["master_key_b64"] not in caplog.text


def test_onboarding_validation_all_providers_accepts_valid_and_rejects_invalid(
    secret_env,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    app = secret_env["app"]
    client, tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="acme",
        display_name="Acme Corp",
        email="owner@acme.test",
    )
    headers = _csrf_headers("acme", csrf_token)

    valid_tokens = {
        "anthropic": "sk-ant-valid-key-alpha-9001",
        "openrouter": "sk-or-v1-valid-key-beta-9002",
        "openai_compatible": "sk-compat-valid-key-gamma-9003",
        "intercom": "dG9rOnZhbGlkLWludGVyY29tLXRva2VuLTkwMDQ=",
        "sentry": "sntrys_valid_sentry_token_9005",
        "github": "github_pat_valid_github_token_9006",
        "intercom_webhook": "whsec_valid_hmac_secret_value_9007",
    }
    invalid_tokens = {
        "anthropic": "sk-ant-BAD-key-alpha-0001",
        "openrouter": "sk-or-v1-BAD-key-beta-0002",
        "openai_compatible": "sk-compat-BAD-key-gamma-0003",
        "intercom": "dG9rOkJBRC1pbnRlcmNvbS10b2tlbi0wMDA0",
        "sentry": "sntrys_BAD_sentry_token_0005",
        "github": "github_pat_BAD_github_token_0006",
    }

    seen_requests: list[tuple[str, str]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_requests.append((request.method, url))

        if url == "https://api.anthropic.com/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            assert body["max_tokens"] == 1
            if request.headers.get("x-api-key") == valid_tokens["anthropic"]:
                return httpx.Response(200, json={"id": "msg_1", "type": "message"})
            # Deliberately echo bad token from upstream to test redaction!
            return httpx.Response(
                401,
                json={"error": {"message": f"Invalid key {request.headers.get('x-api-key')}"}},
            )

        if url == "https://openrouter.ai/api/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            assert body["max_tokens"] == 1
            if request.headers.get("authorization") == f"Bearer {valid_tokens['openrouter']}":
                return httpx.Response(200, json={"id": "gen_1", "choices": []})
            return httpx.Response(401, json={"error": "invalid openrouter key"})

        if url == "https://llm.acme-internal.example/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            assert body["max_tokens"] == 1
            if (
                request.headers.get("authorization")
                == f"Bearer {valid_tokens['openai_compatible']}"
            ):
                return httpx.Response(200, json={"id": "chatcmpl_1", "choices": []})
            return httpx.Response(403, json={"error": "forbidden"})

        if url == "https://api.intercom.io/me":
            if request.headers.get("authorization") == f"Bearer {valid_tokens['intercom']}":
                return httpx.Response(
                    200,
                    json={
                        "type": "admin",
                        "name": "Acme Support",
                        "app": {"id_code": "ws_acme_42", "name": "Acme Helpdesk"},
                    },
                )
            return httpx.Response(401, json={"type": "error.list"})

        if url == "https://sentry.io/api/0/organizations/acme-org/":
            if request.headers.get("authorization") == f"Bearer {valid_tokens['sentry']}":
                return httpx.Response(
                    200,
                    json={"slug": "acme-org", "name": "Acme Engineering"},
                )
            return httpx.Response(401, json={"detail": "Invalid token"})

        if url == "https://api.github.com/repos/acme-org/nexus-app":
            if request.headers.get("authorization") == f"Bearer {valid_tokens['github']}":
                return httpx.Response(
                    200,
                    json={"full_name": "acme-org/nexus-app", "private": True},
                )
            return httpx.Response(401, json={"message": "Bad credentials"})

        return httpx.Response(404, json={"detail": "unexpected url"})

    monkeypatch.setattr(
        onboarding_api,
        "_http_transport",
        httpx.MockTransport(mock_handler),
    )

    # Initial status: not ready, no secrets configured.
    initial_status = client.get("/onboarding/status")
    assert initial_status.status_code == 200
    assert initial_status.json()["ready_for_pipeline"] is False
    assert all(
        not item["configured"] for item in initial_status.json()["providers"]
    )

    # Invalid credentials are rejected with 400 and NOT saved.
    all_responses: list[str] = []

    bad_anthropic = client.put(
        "/onboarding/secrets/llm",
        json={
            "secret": invalid_tokens["anthropic"],
            "llm_provider": "anthropic",
            "llm_model": "claude-3-5-sonnet-20241022",
        },
        headers=headers,
    )
    assert bad_anthropic.status_code == 400
    all_responses.append(bad_anthropic.text)
    assert get_tenant_secret(tenant_id, "llm") is None

    bad_openrouter = client.post(
        "/onboarding/validate/llm",
        json={
            "secret": invalid_tokens["openrouter"],
            "llm_provider": "openrouter",
            "llm_model": "anthropic/claude-3.5-sonnet",
        },
        headers=headers,
    )
    assert bad_openrouter.status_code == 400
    all_responses.append(bad_openrouter.text)

    bad_compat = client.post(
        "/onboarding/validate/llm",
        json={
            "secret": invalid_tokens["openai_compatible"],
            "llm_provider": "openai_compatible",
            "llm_model": "gpt-4o-mini",
            "llm_base_url": "https://llm.acme-internal.example/v1",
        },
        headers=headers,
    )
    assert bad_compat.status_code == 400
    all_responses.append(bad_compat.text)

    bad_intercom = client.put(
        "/onboarding/secrets/intercom",
        json={"secret": invalid_tokens["intercom"]},
        headers=headers,
    )
    assert bad_intercom.status_code == 400
    all_responses.append(bad_intercom.text)
    assert get_tenant_secret(tenant_id, "intercom") is None

    bad_sentry = client.put(
        "/onboarding/secrets/sentry",
        json={"secret": invalid_tokens["sentry"], "sentry_org": "acme-org"},
        headers=headers,
    )
    assert bad_sentry.status_code == 400
    all_responses.append(bad_sentry.text)
    assert get_tenant_secret(tenant_id, "sentry") is None

    bad_github = client.put(
        "/onboarding/secrets/github",
        json={"secret": invalid_tokens["github"], "github_repo": "acme-org/nexus-app"},
        headers=headers,
    )
    assert bad_github.status_code == 400
    all_responses.append(bad_github.text)
    assert get_tenant_secret(tenant_id, "github") is None

    # Validate-only endpoint accepts valid credentials WITHOUT saving.
    val_or = client.post(
        "/onboarding/validate/llm",
        json={
            "secret": valid_tokens["openrouter"],
            "llm_provider": "openrouter",
            "llm_model": "anthropic/claude-3.5-sonnet",
        },
        headers=headers,
    )
    assert val_or.status_code == 200
    assert val_or.json()["valid"] is True
    all_responses.append(val_or.text)
    assert get_tenant_secret(tenant_id, "llm") is None

    val_compat = client.post(
        "/onboarding/validate/llm",
        json={
            "secret": valid_tokens["openai_compatible"],
            "llm_provider": "openai_compatible",
            "llm_model": "gpt-4o-mini",
            "llm_base_url": "https://llm.acme-internal.example/v1",
        },
        headers=headers,
    )
    assert val_compat.status_code == 200
    assert val_compat.json()["valid"] is True
    all_responses.append(val_compat.text)
    assert get_tenant_secret(tenant_id, "llm") is None

    # Save valid credentials for all core providers + intercom_webhook.
    save_llm = client.put(
        "/onboarding/secrets/llm",
        json={
            "secret": valid_tokens["anthropic"],
            "llm_provider": "anthropic",
            "llm_model": "claude-3-5-sonnet-20241022",
        },
        headers=headers,
    )
    assert save_llm.status_code == 200
    assert save_llm.json()["status"] == "saved"
    assert save_llm.json()["key_version"] == 1
    all_responses.append(save_llm.text)

    save_intercom = client.put(
        "/onboarding/secrets/intercom",
        json={"secret": valid_tokens["intercom"]},
        headers=headers,
    )
    assert save_intercom.status_code == 200
    assert save_intercom.json()["metadata"]["workspace_id"] == "ws_acme_42"
    all_responses.append(save_intercom.text)

    save_sentry = client.put(
        "/onboarding/secrets/sentry",
        json={"secret": valid_tokens["sentry"], "sentry_org": "acme-org"},
        headers=headers,
    )
    assert save_sentry.status_code == 200
    assert save_sentry.json()["metadata"]["sentry_org"] == "acme-org"
    all_responses.append(save_sentry.text)

    save_github = client.put(
        "/onboarding/secrets/github",
        json={"secret": valid_tokens["github"], "github_repo": "acme-org/nexus-app"},
        headers=headers,
    )
    assert save_github.status_code == 200
    assert save_github.json()["metadata"]["github_repo"] == "acme-org/nexus-app"
    all_responses.append(save_github.text)

    # Short intercom_webhook secret is rejected; >=16 chars is accepted.
    short_wh = client.put(
        "/onboarding/secrets/intercom_webhook",
        json={"secret": "too-short"},
        headers=headers,
    )
    assert short_wh.status_code == 400
    all_responses.append(short_wh.text)

    save_wh = client.put(
        "/onboarding/secrets/intercom_webhook",
        json={"secret": valid_tokens["intercom_webhook"]},
        headers=headers,
    )
    assert save_wh.status_code == 200
    assert save_wh.json()["key_version"] == 1
    all_responses.append(save_wh.text)

    # Status now reports ready_for_pipeline == True and populated non-secret settings.
    status_resp = client.get("/onboarding/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    all_responses.append(status_resp.text)
    assert status_body["ready_for_pipeline"] is True
    assert status_body["settings"]["llm_provider"] == "anthropic"
    assert status_body["settings"]["llm_model"] == "claude-3-5-sonnet-20241022"
    assert status_body["settings"]["sentry_org"] == "acme-org"
    assert status_body["settings"]["github_repo"] == "acme-org/nexus-app"
    assert status_body["settings"]["intercom_workspace_id"] == "ws_acme_42"
    assert all(
        item["configured"]
        for item in status_body["providers"]
        if item["provider"] != "slack"
    )

    # Verify audit log entries exist and NO secret or master key leaked anywhere.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
    actions = [row["action"] for row in audit_rows]
    assert actions.count("tenant.secret_saved") == 5

    combined_responses = "\n".join(all_responses)
    combined_audit = "\n".join(row["detail_json"] for row in audit_rows)
    combined_logs = caplog.text

    all_sensitive = (
        list(valid_tokens.values())
        + list(invalid_tokens.values())
        + [secret_env["master_key_b64"]]
    )
    for sensitive in all_sensitive:
        assert sensitive not in combined_responses
        assert sensitive not in combined_audit
        assert sensitive not in combined_logs


def test_secret_rotation_takes_effect_immediately_and_deletion_audits(
    secret_env,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    app = secret_env["app"]
    client, tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="rotateco",
        display_name="Rotate Co",
        email="owner@rotateco.test",
    )
    headers = _csrf_headers("rotateco", csrf_token)

    token_v1 = "sntrys_rotate_token_version_one_1111"
    token_v2 = "sntrys_rotate_token_version_two_2222"

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") in (
            f"Bearer {token_v1}",
            f"Bearer {token_v2}",
        ):
            return httpx.Response(200, json={"slug": "rotate-org", "name": "Rotate Org"})
        return httpx.Response(401, json={"detail": "unauthorized"})

    monkeypatch.setattr(
        onboarding_api,
        "_http_transport",
        httpx.MockTransport(mock_handler),
    )

    # First save -> key_version 1.
    r1 = client.put(
        "/onboarding/secrets/sentry",
        json={"secret": token_v1, "sentry_org": "rotate-org"},
        headers=headers,
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "saved"
    assert r1.json()["key_version"] == 1
    assert get_tenant_secret(tenant_id, "sentry") == token_v1

    with get_control_session() as conn:
        ct_v1 = conn.execute(
            "SELECT ciphertext FROM tenant_secrets WHERE tenant_id = ? AND provider = 'sentry'",
            (tenant_id,),
        ).fetchone()["ciphertext"]

    # Rotate WITHOUT re-sending sentry_org (falls back to saved settings_json).
    r2 = client.put(
        "/onboarding/secrets/sentry",
        json={"secret": token_v2},
        headers=headers,
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "rotated"
    assert r2.json()["key_version"] == 2

    # Immediate read returns rotated secret with no restart.
    assert get_tenant_secret(tenant_id, "sentry") == token_v2

    with get_control_session() as conn:
        row_v2 = conn.execute(
            "SELECT ciphertext, key_version FROM tenant_secrets WHERE tenant_id = ? AND provider = 'sentry'",
            (tenant_id,),
        ).fetchone()
    assert row_v2["key_version"] == 2
    assert row_v2["ciphertext"] != ct_v1
    assert token_v2 not in row_v2["ciphertext"]

    # Delete secret.
    del_resp = client.delete("/onboarding/secrets/sentry", headers=headers)
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True
    assert get_tenant_secret(tenant_id, "sentry") is None

    status_after = client.get("/onboarding/status").json()
    sentry_status = next(p for p in status_after["providers"] if p["provider"] == "sentry")
    assert sentry_status["configured"] is False
    assert sentry_status["key_version"] is None

    # Verify audit trail.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ? ORDER BY created_at ASC",
            (tenant_id,),
        ).fetchall()
    actions = [row["action"] for row in audit_rows]
    assert "tenant.secret_saved" in actions
    assert "tenant.secret_rotated" in actions
    assert "tenant.secret_deleted" in actions

    audit_blob = " ".join(row["detail_json"] for row in audit_rows)
    for secret in (token_v1, token_v2, secret_env["master_key_b64"]):
        assert secret not in audit_blob
        assert secret not in caplog.text
        assert secret not in r1.text
        assert secret not in r2.text


def test_settings_endpoint_validation_rejects_secrets_and_unsafe_urls(
    secret_env,
    monkeypatch,
):
    app = secret_env["app"]
    client, tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="settingsco",
        display_name="Settings Co",
        email="owner@settingsco.test",
    )
    headers = _csrf_headers("settingsco", csrf_token)

    # Valid non-secret settings update.
    ok_resp = client.put(
        "/onboarding/settings",
        json={
            "llm_provider": "openai_compatible",
            "llm_model": "llama-3.1-70b",
            "llm_base_url": "http://localhost:11434/v1/",
            "sentry_org": "settings-org",
            "github_repo": "settings-org/backend",
            "intercom_workspace_id": "ws_12345",
        },
        headers=headers,
    )
    assert ok_resp.status_code == 200
    saved = ok_resp.json()["settings"]
    assert saved["llm_base_url"] == "http://localhost:11434/v1"
    assert saved["github_repo"] == "settings-org/backend"
    assert get_tenant_provider_settings(tenant_id) == saved

    # Reject secret-looking keys explicitly.
    for bad_key in ("api_key", "token", "secret", "password", "llm_api_key"):
        resp = client.put(
            "/onboarding/settings",
            json={bad_key: "sk-must-not-be-stored-in-settings"},
            headers=headers,
        )
        assert resp.status_code == 400
        assert "sk-must-not-be-stored-in-settings" not in resp.text

    # Reject SSRF-unsafe and malformed URLs.
    unsafe_urls = [
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "http://api.external.example/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?secret=1",
    ]
    for url in unsafe_urls:
        resp = client.put(
            "/onboarding/settings",
            json={"llm_base_url": url},
            headers=headers,
        )
        assert resp.status_code == 400, f"Expected 400 for {url}, got {resp.status_code}"

    # Reject http://localhost in PRODUCTION_MODE.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    with pytest.raises(InvalidTenantSettingsError):
        update_tenant_provider_settings(
            tenant_id,
            {"llm_base_url": "http://localhost:11434/v1"},
        )
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)

    # Reject invalid github_repo and sentry_org.
    assert (
        client.put(
            "/onboarding/settings",
            json={"github_repo": "../etc/passwd"},
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/onboarding/settings",
            json={"sentry_org": "org/../../admin"},
            headers=headers,
        ).status_code
        == 400
    )

    # Verify audit event was recorded for the valid settings update.
    with get_control_session() as conn:
        rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ? AND action = 'tenant.settings_updated'",
            (tenant_id,),
        ).fetchall()
    assert len(rows) == 1
    assert "updated_keys" in json.loads(rows[0]["detail_json"])


def test_cross_tenant_isolation_and_auth_csrf_enforcement(secret_env):
    app = secret_env["app"]
    client_a, tenant_a_id, csrf_a = _create_authenticated_tenant_client(
        app,
        slug="alpha-iso",
        display_name="Alpha Iso",
        email="owner@alpha-iso.test",
    )
    client_b, tenant_b_id, csrf_b = _create_authenticated_tenant_client(
        app,
        slug="beta-iso",
        display_name="Beta Iso",
        email="owner@beta-iso.test",
    )

    # Unauthenticated requests -> 401.
    anon = TestClient(app, base_url="https://alpha-iso.example.com")
    assert anon.get("/onboarding/status").status_code == 401
    assert anon.put("/onboarding/settings", json={"sentry_org": "x"}).status_code == 401
    assert (
        anon.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": "whsec_unauth_1234567890"},
        ).status_code
        == 401
    )
    assert anon.delete("/onboarding/secrets/intercom_webhook").status_code == 401

    # Missing Origin / CSRF token -> 403.
    assert (
        client_a.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": "whsec_no_csrf_1234567890"},
        ).status_code
        == 403
    )
    assert (
        client_a.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": "whsec_bad_csrf_1234567890"},
            headers={
                "Origin": "https://alpha-iso.example.com",
                "X-CSRF-Token": "wrong-csrf-token",
            },
        ).status_code
        == 403
    )
    assert (
        client_a.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": "whsec_cross_origin_1234567890"},
            headers={
                "Origin": "https://evil.example",
                "X-CSRF-Token": csrf_a,
            },
        ).status_code
        == 403
    )

    # Tenant A and Tenant B each save their own secrets.
    secret_a = "whsec_alpha_tenant_exclusive_secret_1111"
    secret_b = "whsec_beta_tenant_exclusive_secret_2222"

    assert (
        client_a.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": secret_a},
            headers=_csrf_headers("alpha-iso", csrf_a),
        ).status_code
        == 200
    )
    assert (
        client_b.put(
            "/onboarding/secrets/intercom_webhook",
            json={"secret": secret_b},
            headers=_csrf_headers("beta-iso", csrf_b),
        ).status_code
        == 200
    )

    # Tenant A's session cookie cannot access Tenant B's host (401).
    cookie_a = client_a.cookies.get(settings.SESSION_COOKIE_NAME)
    assert cookie_a
    cross_host = TestClient(app, base_url="https://beta-iso.example.com")
    cross_host.cookies.set(settings.SESSION_COOKIE_NAME, cookie_a)
    assert cross_host.get("/onboarding/status").status_code == 401
    assert (
        cross_host.delete(
            "/onboarding/secrets/intercom_webhook",
            headers=_csrf_headers("beta-iso", csrf_a),
        ).status_code
        == 401
    )

    # Tenant A deleting its own secret does not affect Tenant B.
    assert (
        client_a.delete(
            "/onboarding/secrets/intercom_webhook",
            headers=_csrf_headers("alpha-iso", csrf_a),
        ).status_code
        == 200
    )
    assert get_tenant_secret(tenant_a_id, "intercom_webhook") is None
    assert get_tenant_secret(tenant_b_id, "intercom_webhook") == secret_b


def test_network_error_redaction_and_unsupported_provider(secret_env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    app = secret_env["app"]
    client, tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="neterr",
        display_name="Net Error Co",
        email="owner@neterr.test",
    )
    headers = _csrf_headers("neterr", csrf_token)

    secret_token = "sk-ant-network-error-secret-55555"

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed with {secret_token}")

    monkeypatch.setattr(
        onboarding_api,
        "_http_transport",
        httpx.MockTransport(failing_handler),
    )

    resp = client.put(
        "/onboarding/secrets/llm",
        json={
            "secret": secret_token,
            "llm_provider": "anthropic",
            "llm_model": "claude-3-5-sonnet-20241022",
        },
        headers=headers,
    )
    assert resp.status_code == 400
    assert secret_token not in resp.text
    assert secret_token not in caplog.text
    assert get_tenant_secret(tenant_id, "llm") is None

    # Unsupported provider rejected with 400.
    bad_provider = client.put(
        "/onboarding/secrets/unknown_provider",
        json={"secret": "some-value-1234567890"},
        headers=headers,
    )
    assert bad_provider.status_code == 400

    with pytest.raises(InvalidSecretProviderError):
        delete_tenant_secret(tenant_id, "unknown_provider")

    # Direct unit test of redact_secret_value helper.
    scrubbed = redact_secret_value(
        f"Failed with {secret_token} and Bearer anothersecret12345",
        secret_token,
    )
    assert secret_token not in scrubbed
    assert "anothersecret12345" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_production_mode_key_permissions_and_redirect_and_body_bounds(
    secret_env,
    monkeypatch,
):
    # PRODUCTION_MODE enforces 0600 even if ENFORCE_KEY_FILE_PERMISSIONS is False.
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", False)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    os.chmod(secret_env["master_key_path"], 0o640)
    with pytest.raises(SecretMasterKeyError, match="0600"):
        load_master_key(secret_env["master_key_path"])

    # Restore valid permissions and non-prod for HTTP transport checks.
    os.chmod(secret_env["master_key_path"], 0o600)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)

    app = secret_env["app"]
    client, _tenant_id, csrf_token = _create_authenticated_tenant_client(
        app,
        slug="bounds",
        display_name="Bounds Co",
        email="owner@bounds.test",
    )
    headers = _csrf_headers("bounds", csrf_token)

    def redirect_and_large_handler(request: httpx.Request) -> httpx.Response:
        if "redirect" in str(request.url):
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"},
            )
        # Return >64 KiB JSON body to confirm bounded streaming does not crash.
        return httpx.Response(200, content=b"x" * 100_000)

    monkeypatch.setattr(
        onboarding_api,
        "_http_transport",
        httpx.MockTransport(redirect_and_large_handler),
    )

    # Redirects are NOT followed and are rejected with 400.
    redir_resp = client.post(
        "/onboarding/validate/llm",
        json={
            "secret": "sk-compat-redirect-test-12345",
            "llm_provider": "openai_compatible",
            "llm_model": "gpt-4o-mini",
            "llm_base_url": "https://redirect.example.com/v1",
        },
        headers=headers,
    )
    assert redir_resp.status_code == 400
    assert "sk-compat-redirect-test-12345" not in redir_resp.text

    # Oversized 200 response is safely truncated and succeeds without crashing.
    large_resp = client.post(
        "/onboarding/validate/intercom",
        json={"secret": "dG9rOmxhcmdlLXJlc3BvbnNlLXRva2VuLTEyMzQ1"},
        headers=headers,
    )
    assert large_resp.status_code == 200
    assert large_resp.json()["valid"] is True
    assert large_resp.json()["metadata"] == {}

