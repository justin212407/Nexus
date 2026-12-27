"""Tests for cloud runtime configuration (Issue #61).

Covers:
- Environment-variable master key loading (`NEXUS_MASTER_KEY`) with precedence
  and fail-closed validation.
- Proxy-safe public URL resolution (`APP_PUBLIC_URL`, `X-Forwarded-Host`,
  `X-Forwarded-Proto`) in `auth/email.py` and `api/sso_mfa.py`.
- Render-compatible `$PORT` binding and `exec uvicorn` in `Dockerfile`.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest
from starlette.requests import Request

from api.sso_mfa import _build_oidc_callback_uri
from auth.email import (
    build_tenant_base_url,
    extract_forwarded_host,
    validate_public_base_url,
)
from config import settings
from tenants.secrets import (
    SecretMasterKeyError,
    decrypt_secret,
    encrypt_secret,
    load_master_key,
    redact_secret_value,
)


def _make_request(
    *,
    scheme: str = "http",
    host: str = "nexus-api.onrender.com",
    path: str = "/auth/signup",
    extra_headers: dict[str, str] | None = None,
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = []
    if host:
        raw_headers.append((b"host", host.encode("latin-1")))
    for key, value in (extra_headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 12345),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Master key environment-variable loading & precedence
# ---------------------------------------------------------------------------


def test_load_master_key_from_hex_env_var_and_roundtrip(monkeypatch, tmp_path):
    key_bytes = os.urandom(32)
    hex_key = key_bytes.hex()
    missing_file = tmp_path / "does_not_exist.key"

    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(missing_file))
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", hex_key)

    loaded = load_master_key()
    assert loaded == key_bytes

    plaintext = f"test-secret-{os.urandom(8).hex()}"
    ciphertext = encrypt_secret(
        plaintext,
        tenant_id="ten_0123456789abcdef",
        provider="llm",
        key_version=1,
    )
    assert plaintext not in ciphertext
    assert hex_key not in ciphertext
    assert (
        decrypt_secret(
            ciphertext,
            tenant_id="ten_0123456789abcdef",
            provider="llm",
            key_version=1,
        )
        == plaintext
    )


def test_load_master_key_from_urlsafe_and_standard_base64_env_var(monkeypatch, tmp_path):
    missing_file = tmp_path / "missing_master.key"
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(missing_file))

    # Unpadded URL-safe base64
    key_urlsafe = os.urandom(32)
    urlsafe_str = base64.urlsafe_b64encode(key_urlsafe).decode("ascii").rstrip("=")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", f"  {urlsafe_str}\n")
    assert load_master_key() == key_urlsafe

    # Standard base64 with empty NEXUS_MASTER_KEY_FILE
    key_std = os.urandom(32)
    std_str = base64.b64encode(key_std).decode("ascii")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", "")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", std_str)
    assert load_master_key() == key_std


@pytest.mark.parametrize(
    "bad_key",
    [
        "too-short-key",
        "not-valid-hex-or-base64-material-with-32-chars!!",
        "a" * 32,  # 32 ASCII chars must NOT be accepted as raw binary from env var
        "z" * 64,  # 64 chars but non-hex
        base64.urlsafe_b64encode(b"only-16-bytes!!!").decode("ascii"),
    ],
)
def test_load_master_key_rejects_malformed_env_var_without_leaking(
    monkeypatch, tmp_path, bad_key
):
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", bad_key)

    with pytest.raises(SecretMasterKeyError) as exc_info:
        load_master_key()

    assert bad_key not in str(exc_info.value)


def test_load_master_key_fails_closed_when_both_file_and_env_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", "   ")

    with pytest.raises(SecretMasterKeyError):
        load_master_key()

    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", "")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", "")
    with pytest.raises(SecretMasterKeyError):
        load_master_key()


def test_master_key_file_precedence_and_explicit_key_file_arg(monkeypatch, tmp_path):
    file_key = os.urandom(32)
    env_key = os.urandom(32)
    explicit_key = os.urandom(32)

    key_path = tmp_path / "configured_master.key"
    key_path.write_text(f"{file_key.hex()}\n", encoding="utf-8")
    os.chmod(key_path, 0o600)

    explicit_path = tmp_path / "explicit_master.key"
    explicit_path.write_text(f"{explicit_key.hex()}\n", encoding="utf-8")
    os.chmod(explicit_path, 0o600)

    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(key_path))
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", env_key.hex())
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)

    # Configured file exists on disk -> file wins over NEXUS_MASTER_KEY env var.
    assert load_master_key() == file_key

    # Explicit key_file argument always loads from that file.
    assert load_master_key(key_file=explicit_path) == explicit_key

    # Explicit missing key_file fails closed even when NEXUS_MASTER_KEY is set.
    with pytest.raises(SecretMasterKeyError):
        load_master_key(key_file=tmp_path / "explicit_missing.key")

    # Existing file with loose permissions fails closed even when NEXUS_MASTER_KEY is set.
    os.chmod(key_path, 0o644)
    with pytest.raises(SecretMasterKeyError, match="0600"):
        load_master_key()


def test_redact_secret_value_scrubs_env_master_key(monkeypatch):
    env_key = os.urandom(32).hex()
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY", env_key)

    scrubbed = redact_secret_value(f"error loading key={env_key} context")
    assert env_key not in scrubbed
    assert "[REDACTED]" in scrubbed


# ---------------------------------------------------------------------------
# Proxy-safe public URL validation & resolution
# ---------------------------------------------------------------------------


def test_validate_public_base_url_accepts_valid_urls(monkeypatch):
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    assert validate_public_base_url("https://nexus.vercel.app/") == "https://nexus.vercel.app"
    assert validate_public_base_url("https://NEXUS.Vercel.App///") == "https://nexus.vercel.app"
    assert (
        validate_public_base_url("https://nexus.example.com:8443/app/")
        == "https://nexus.example.com:8443/app"
    )
    assert validate_public_base_url("http://localhost:5173/") == "http://localhost:5173"
    assert validate_public_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    assert validate_public_base_url("http://testserver") == "http://testserver"


@pytest.mark.parametrize(
    "bad_url,prod_mode",
    [
        ("", False),
        ("   ", False),
        ("https://user:pass@nexus.vercel.app", False),
        ("https://user@nexus.vercel.app", False),
        ("https://nexus.vercel.app?next=/admin", False),
        ("https://nexus.vercel.app#section", False),
        ("https://nexus.vercel.app\r\nX-Injected: 1", False),
        ("https://nexus.vercel.app\n", False),
        ("https://nexus.vercel.app/path with space", False),
        ("http://nexus.vercel.app", False),
        ("http://localhost:5173", True),
        ("http://127.0.0.1:8000", True),
        ("http://testserver", True),
        ("javascript:alert(1)", False),
        ("ftp://nexus.vercel.app", False),
        ("https://", False),
        ("https://nexus.vercel.app\\evil.com", False),
    ],
)
def test_validate_public_base_url_rejects_unsafe_values(monkeypatch, bad_url, prod_mode):
    monkeypatch.setattr(settings, "PRODUCTION_MODE", prod_mode)
    with pytest.raises(ValueError):
        validate_public_base_url(bad_url)


def test_build_tenant_base_url_precedence_and_proxy_handling(monkeypatch):
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "APP_PUBLIC_SCHEME", "https")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)

    req = _make_request(
        scheme="http",
        host="nexus-api.onrender.com",
        extra_headers={
            "X-Forwarded-Host": "nexus.vercel.app, internal.proxy",
            "X-Forwarded-Proto": "https, http",
        },
    )

    # 1. BASE_DOMAIN wins over APP_PUBLIC_URL (multi-tenant subdomain mode unchanged).
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://nexus.vercel.app/")
    assert build_tenant_base_url("acme", req) == "https://acme.example.com"

    # 2. APP_PUBLIC_URL used when BASE_DOMAIN is empty (trailing slash stripped).
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://nexus.vercel.app/")
    assert build_tenant_base_url("default", req) == "https://nexus.vercel.app"

    # 3. Invalid APP_PUBLIC_URL raises ValueError fail-closed.
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://user:pass@nexus.vercel.app")
    with pytest.raises(ValueError):
        build_tenant_base_url("default", req)

    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://nexus.vercel.app?foo=bar")
    with pytest.raises(ValueError):
        build_tenant_base_url("default", req)

    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "http://localhost:8000")
    with pytest.raises(ValueError):
        build_tenant_base_url("default", req)

    # 4. TRUST_PROXY_HEADERS=False ignores forged X-Forwarded-Host / X-Forwarded-Proto.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    assert build_tenant_base_url("default", req) == "http://nexus-api.onrender.com"

    # 5. TRUST_PROXY_HEADERS=True honors first valid X-Forwarded-Host & X-Forwarded-Proto.
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    assert build_tenant_base_url("default", req) == "https://nexus.vercel.app"

    # 6. PRODUCTION_MODE forces https even if X-Forwarded-Proto says http.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    http_proto_req = _make_request(
        scheme="http",
        host="nexus-api.onrender.com",
        extra_headers={
            "X-Forwarded-Host": "Nexus.Vercel.App",
            "X-Forwarded-Proto": "http",
        },
    )
    assert build_tenant_base_url("default", http_proto_req) == "https://nexus.vercel.app"

    # 7. Invalid / injected X-Forwarded-Host is rejected and falls back to Host header.
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    for bad_xfh in (
        "evil.com\r\nX-Injected: 1",
        "evil.com bad-host",
        "user:pass@evil.com",
        "evil.com/path",
    ):
        bad_req = _make_request(
            scheme="http",
            host="localhost:8000",
            extra_headers={"X-Forwarded-Host": bad_xfh},
        )
        assert extract_forwarded_host(bad_req) is None
        assert build_tenant_base_url("default", bad_req) == "http://localhost:8000"


def test_build_oidc_callback_uri_public_url_and_proxy_handling(monkeypatch):
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "nexus.vercel.app,nexus-api.onrender.com,localhost,127.0.0.1,testserver",
    )

    # 1. APP_PUBLIC_URL used when BASE_DOMAIN is empty.
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://nexus.vercel.app/")
    proxy_req = _make_request(scheme="http", host="nexus-api.onrender.com")
    assert (
        _build_oidc_callback_uri(proxy_req, "default", "google")
        == "https://nexus.vercel.app/auth/oidc/google/callback"
    )

    # 2. BASE_DOMAIN configured preserves subdomain host behavior (ignores APP_PUBLIC_URL).
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "https://nexus.vercel.app")
    sub_req = _make_request(scheme="https", host="acme.example.com")
    assert (
        _build_oidc_callback_uri(sub_req, "acme", "google")
        == "https://acme.example.com/auth/oidc/google/callback"
    )

    # 3. TRUST_PROXY_HEADERS=True honors allowed X-Forwarded-Host and forces https in prod.
    monkeypatch.setattr(settings, "BASE_DOMAIN", "")
    monkeypatch.setattr(settings, "APP_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    allowed_xfh_req = _make_request(
        scheme="http",
        host="nexus-api.onrender.com",
        extra_headers={
            "X-Forwarded-Host": "nexus.vercel.app",
            "X-Forwarded-Proto": "http",
        },
    )
    assert (
        _build_oidc_callback_uri(allowed_xfh_req, "default", "microsoft")
        == "https://nexus.vercel.app/auth/oidc/microsoft/callback"
    )

    # 4. Disallowed X-Forwarded-Host is ignored even when TRUST_PROXY_HEADERS=True.
    evil_xfh_req = _make_request(
        scheme="http",
        host="nexus-api.onrender.com",
        extra_headers={
            "X-Forwarded-Host": "attacker.evil.example",
            "X-Forwarded-Proto": "https",
        },
    )
    assert (
        _build_oidc_callback_uri(evil_xfh_req, "default", "google")
        == "https://nexus-api.onrender.com/auth/oidc/google/callback"
    )

    # 5. TRUST_PROXY_HEADERS=False ignores X-Forwarded-Host even if allowed.
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    assert (
        _build_oidc_callback_uri(allowed_xfh_req, "default", "google")
        == "http://nexus-api.onrender.com/auth/oidc/google/callback"
    )


# ---------------------------------------------------------------------------
# Dockerfile Render-compatible $PORT binding
# ---------------------------------------------------------------------------


def test_dockerfile_cmd_uses_exec_uvicorn_with_port_env_and_single_worker():
    dockerfile_path = Path(__file__).resolve().parent.parent / "Dockerfile"
    content = dockerfile_path.read_text(encoding="utf-8")

    cmd_lines = [line.strip() for line in content.splitlines() if line.strip().startswith("CMD ")]
    assert len(cmd_lines) >= 1
    final_cmd = cmd_lines[-1]
    assert final_cmd.startswith("CMD [")
    parsed_cmd = json.loads(final_cmd[len("CMD ") :])

    assert parsed_cmd[:2] == ["sh", "-c"]
    assert len(parsed_cmd) == 3
    shell_cmd = parsed_cmd[2]
    assert "exec uvicorn main:app" in shell_cmd
    assert "--host 0.0.0.0" in shell_cmd
    assert "${PORT:-8000}" in shell_cmd
    assert "--workers 1" in shell_cmd
    assert "--proxy-headers" in shell_cmd

    # HEALTHCHECK also respects PORT with 8000 default.
    assert "HEALTHCHECK" in content
    assert "os.environ.get('PORT')" in content
    assert "'8000'" in content
