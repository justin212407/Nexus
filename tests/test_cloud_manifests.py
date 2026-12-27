"""Validation tests for Vercel + Render + Neon zero-cost cloud manifests (Issue #63)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RENDER_YAML_PATH = REPO_ROOT / "render.yaml"
VERCEL_JSON_PATH = REPO_ROOT / "frontend" / "vercel.json"
ENV_CLOUD_PATH = REPO_ROOT / ".env.cloud.example"
ADR_0013_PATH = (
    REPO_ROOT
    / "docs"
    / "deploy"
    / "decisions"
    / "0013-vercel-render-neon-zero-cost-deployment.md"
)
RUNBOOK_PATH = REPO_ROOT / "docs" / "deploy" / "runbooks" / "vercel-render-neon.md"
DEPLOY_README_PATH = REPO_ROOT / "docs" / "deploy" / "README.md"

RENDER_PLACEHOLDER_ORIGIN = "https://YOUR_RENDER_SERVICE.onrender.com"


def _vercel_source_to_regex(source: str) -> re.Pattern[str]:
    """Convert a Vercel rewrite source pattern into a path-to-regexp-compatible regex.

    In Vercel's path-to-regexp engine, `/:path*` matches zero or more path segments,
    so `/onboarding/:path*` would match `/onboarding` itself. Modeling that accurately
    guarantees tests catch accidental hijacking of SPA page routes.
    """
    if source == "/(.*)":
        return re.compile(r"^/.*$")
    if source.endswith("/:path*"):
        prefix = re.escape(source[: -len("/:path*")])
        return re.compile(rf"^{prefix}(?:/.*)?$")
    if source.endswith("/:path+"):
        prefix = re.escape(source[: -len("/:path+")])
        return re.compile(rf"^{prefix}/.+$")
    return re.compile(rf"^{re.escape(source)}$")


def _resolve_vercel_rewrite(rewrites: list[dict], path: str) -> str | None:
    """Return the first matching Vercel rewrite destination for a given request path."""
    for rule in rewrites:
        if _vercel_source_to_regex(rule["source"]).match(path):
            return rule["destination"]
    return None


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"Malformed env line in {path.name}: {line}"
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


# ---------------------------------------------------------------------------
# render.yaml tests
# ---------------------------------------------------------------------------


def test_render_blueprint_schema_and_safe_defaults():
    assert RENDER_YAML_PATH.is_file(), "render.yaml must exist at repository root"
    raw_text = RENDER_YAML_PATH.read_text(encoding="utf-8")
    assert "\u2014" not in raw_text, "render.yaml must not contain em dashes"

    data = yaml.safe_load(raw_text)
    assert isinstance(data, dict)
    services = data.get("services")
    assert isinstance(services, list) and len(services) == 1

    service = services[0]
    assert service["type"] == "web"
    assert service["name"] == "nexus-api"
    assert service["runtime"] == "docker"
    assert service["dockerfilePath"] == "./Dockerfile"
    assert service["plan"] == "free"
    assert service["autoDeploy"] is True
    assert service["healthCheckPath"] == "/health"

    env_vars = service.get("envVars")
    assert isinstance(env_vars, list) and len(env_vars) > 0

    keys = [entry["key"] for entry in env_vars]
    assert len(keys) == len(set(keys)), "Duplicate envVars keys found in render.yaml"

    by_key = {entry["key"]: entry for entry in env_vars}

    expected_defaults = {
        "PRODUCTION_MODE": "true",
        "DEMO_MODE": "false",
        "SINGLE_HOST_MODE": "true",
        "BASE_DOMAIN": "",
        "DOCS_ENABLED": "false",
        "SECURE_HEADERS": "true",
        "RATE_LIMIT_ENABLED": "true",
        "TRUST_PROXY_HEADERS": "true",
        "FORWARDED_ALLOW_IPS": "*",
        "JOB_WORKER_ENABLED": "true",
        "JOB_MAX_CONCURRENCY": "2",
        "SIGNUP_ENABLED": "true",
        "EMAIL_PROVIDER": "brevo",
        "LOG_LEVEL": "INFO",
    }
    for key, expected_value in expected_defaults.items():
        assert key in by_key, f"Missing required default env var {key} in render.yaml"
        assert by_key[key].get("value") == expected_value
        assert "sync" not in by_key[key]

    expected_unsynced = {
        "CONTROL_DATABASE_URL",
        "NEXUS_MASTER_KEY",
        "APP_PUBLIC_URL",
        "ALLOWED_HOSTS",
        "EMAIL_FROM",
        "BREVO_API_KEY",
        "CORS_ALLOW_ORIGINS",
        "TURNSTILE_SITE_KEY",
        "TURNSTILE_SECRET_KEY",
    }
    for key in expected_unsynced:
        assert key in by_key, f"Missing sync:false env var {key} in render.yaml"
        assert by_key[key].get("sync") is False
        assert "value" not in by_key[key], f"Sensitive key {key} must not hardcode a value"

    # Ensure zero leaked secrets or unsafe dev bypass values in render.yaml.
    lower_text = raw_text.lower()
    for forbidden in ("demo_bypass", "xkeysib-", "ghp_", "sk-ant-"):
        assert forbidden not in lower_text
    assert not re.search(r"\bre_[A-Za-z0-9_]{16,}\b", raw_text)


# ---------------------------------------------------------------------------
# frontend/vercel.json tests
# ---------------------------------------------------------------------------


def test_vercel_manifest_framework_rewrites_and_headers():
    assert VERCEL_JSON_PATH.is_file(), "frontend/vercel.json must exist"
    raw_text = VERCEL_JSON_PATH.read_text(encoding="utf-8")
    assert "\u2014" not in raw_text, "frontend/vercel.json must not contain em dashes"

    config = json.loads(raw_text)
    assert config["framework"] == "vite"
    assert config["buildCommand"] == "npm run build"
    assert config["outputDirectory"] == "dist"

    rewrites = config.get("rewrites")
    assert isinstance(rewrites, list) and len(rewrites) > 1
    assert rewrites[-1] == {"source": "/(.*)", "destination": "/index.html"}

    # Every backend API rewrite must target the Render placeholder origin and appear
    # strictly before the SPA fallback.
    for rule in rewrites[:-1]:
        assert rule["destination"].startswith(f"{RENDER_PLACEHOLDER_ORIGIN}/"), (
            f"Unexpected rewrite destination: {rule}"
        )
        assert not rule["source"].startswith("/internal"), (
            "Internal Caddy routes must never be proxied via Vercel"
        )

    # All backend API paths must resolve to the Render backend proxy.
    backend_paths = [
        "/health",
        "/ready",
        "/auth/signup",
        "/auth/login",
        "/auth/logout",
        "/auth/me",
        "/auth/verify-email",
        "/auth/verify-email/resend",
        "/auth/password-reset/request",
        "/auth/password-reset/confirm",
        "/auth/mfa/status",
        "/auth/mfa/totp/enroll",
        "/auth/oidc/providers",
        "/auth/oidc/google/start",
        "/auth/oidc/google/callback",
        "/admin/login",
        "/admin/me",
        "/admin/logout",
        "/admin/config",
        "/admin/tenants",
        "/admin/tenants/ten_123/suspend",
        "/admin/tenants/ten_123/activate",
        "/admin/tenants/ten_123/export",
        "/admin/tenants/ten_123",
        "/admin/audit",
        "/admin/jobs/job_123",
        "/onboarding/status",
        "/onboarding/settings",
        "/onboarding/validate/llm",
        "/onboarding/secrets/llm",
        "/tenant/config",
        "/tenant/usage",
        "/tenant/custom-domain",
        "/tenant/custom-domain/verify",
        "/history",
        "/stats",
        "/tickets/config",
        "/tickets/tkt_123/reply",
        "/tickets/tkt_123/escalate",
        "/tickets/tkt_123/resolve",
        "/webhook/intercom",
        "/webhook/intercom/acme",
        "/stream",
        "/demo/samples",
    ]
    for path in backend_paths:
        destination = _resolve_vercel_rewrite(rewrites, path)
        assert destination is not None and destination.startswith(
            f"{RENDER_PLACEHOLDER_ORIGIN}/"
        ), f"Backend path {path} did not route to Render (got {destination!r})"

    # SPA page routes must NOT be hijacked by backend API rewrites.
    spa_routes = [
        "/",
        "/marketing",
        "/login",
        "/signup",
        "/verify-email",
        "/reset-password",
        "/onboarding",
        "/settings",
        "/admin",
        "/terms",
        "/privacy",
        "/dpa",
        "/subprocessors",
        "/security",
        "/status",
    ]
    for path in spa_routes:
        destination = _resolve_vercel_rewrite(rewrites, path)
        assert destination == "/index.html", (
            f"SPA route {path} was hijacked by rewrite destination {destination!r}"
        )

    # Internal Caddy allow endpoint must NEVER proxy to Render.
    assert _resolve_vercel_rewrite(rewrites, "/internal/caddy/allow") == "/index.html"

    # Security headers must match Caddyfile hardening baseline.
    header_rules = {rule["source"]: rule["headers"] for rule in config.get("headers", [])}
    assert "/(.*)" in header_rules
    global_headers = {item["key"]: item["value"] for item in header_rules["/(.*)"]}

    assert global_headers["X-Content-Type-Options"] == "nosniff"
    assert global_headers["X-Frame-Options"] == "DENY"
    assert global_headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "max-age=31536000" in global_headers["Strict-Transport-Security"]
    assert "includeSubDomains" in global_headers["Strict-Transport-Security"]
    assert "camera=()" in global_headers["Permissions-Policy"]
    assert "microphone=()" in global_headers["Permissions-Policy"]
    assert global_headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert "default-src 'self'" in global_headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in global_headers["Content-Security-Policy"]


# ---------------------------------------------------------------------------
# .env.cloud.example tests
# ---------------------------------------------------------------------------


def test_env_cloud_example_keys_and_safety():
    assert ENV_CLOUD_PATH.is_file(), ".env.cloud.example must exist"
    raw_text = ENV_CLOUD_PATH.read_text(encoding="utf-8")
    assert "\u2014" not in raw_text, ".env.cloud.example must not contain em dashes"
    assert "openssl rand -hex 32" in raw_text

    env_map = _parse_env_file(ENV_CLOUD_PATH)
    required_keys = {
        "CONTROL_DATABASE_URL",
        "DATABASE_URL",
        "NEXUS_MASTER_KEY",
        "PRODUCTION_MODE",
        "DEMO_MODE",
        "LOCAL_DEV_BYPASS",
        "SINGLE_HOST_MODE",
        "BASE_DOMAIN",
        "APP_PUBLIC_URL",
        "ALLOWED_HOSTS",
        "CORS_ALLOW_ORIGINS",
        "TRUST_PROXY_HEADERS",
        "FORWARDED_ALLOW_IPS",
        "DOCS_ENABLED",
        "SECURE_HEADERS",
        "RATE_LIMIT_ENABLED",
        "SIGNUP_ENABLED",
        "EMAIL_PROVIDER",
        "EMAIL_FROM",
        "BREVO_API_KEY",
        "RESEND_API_KEY",
        "TURNSTILE_ENABLED",
        "TURNSTILE_SITE_KEY",
        "TURNSTILE_SECRET_KEY",
        "JOB_WORKER_ENABLED",
        "JOB_MAX_CONCURRENCY",
        "LOG_LEVEL",
    }
    missing = required_keys - env_map.keys()
    assert not missing, f"Missing keys in .env.cloud.example: {sorted(missing)}"

    assert env_map["PRODUCTION_MODE"] == "true"
    assert env_map["DEMO_MODE"] == "false"
    assert env_map["LOCAL_DEV_BYPASS"] == "false"
    assert env_map["SINGLE_HOST_MODE"] == "true"
    assert env_map["BASE_DOMAIN"] == ""
    assert env_map["DOCS_ENABLED"] == "false"
    assert env_map["SECURE_HEADERS"] == "true"
    assert env_map["RATE_LIMIT_ENABLED"] == "true"
    assert env_map["TRUST_PROXY_HEADERS"] == "true"
    assert env_map["CONTROL_DATABASE_URL"].startswith("postgresql://")
    assert "sslmode=require" in env_map["CONTROL_DATABASE_URL"]
    assert env_map["APP_PUBLIC_URL"].startswith("https://")
    assert "*" not in env_map["CORS_ALLOW_ORIGINS"]
    assert "*" not in [h.strip() for h in env_map["ALLOWED_HOSTS"].split(",")]

    # Ensure placeholder master key is not a real 64-char hex secret.
    assert not re.fullmatch(r"[0-9a-fA-F]{64}", env_map["NEXUS_MASTER_KEY"])

    # Ensure zero dangerous bypasses or real token prefixes.
    lower_text = raw_text.lower()
    for forbidden in ("demo_bypass", "xkeysib-", "ghp_", "sk-ant-"):
        assert forbidden not in lower_text


# ---------------------------------------------------------------------------
# Documentation (ADR 0013, Runbook, README) tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "doc_path",
    [ADR_0013_PATH, RUNBOOK_PATH, DEPLOY_README_PATH],
)
def test_cloud_docs_exist_and_have_no_em_dashes(doc_path: Path):
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    assert "\u2014" not in text, f"Em dash found in {doc_path}"


def test_adr_0013_and_runbook_cover_required_architecture_and_links():
    adr_text = ADR_0013_PATH.read_text(encoding="utf-8")
    for heading in (
        "## Status",
        "## Date",
        "## Context",
        "## Decision",
        "## Consequences",
        "## Alternatives considered",
        "## Validation",
        "## Sources",
    ):
        assert heading in adr_text, f"ADR 0013 missing section {heading}"
    assert "Oracle" in adr_text
    assert "__Secure-nexus_session" in adr_text
    assert "15 minutes" in adr_text

    runbook_text = RUNBOOK_PATH.read_text(encoding="utf-8")
    for required_snippet in (
        "sslmode=require",
        "openssl rand -hex 32",
        "render.yaml",
        "frontend/vercel.json",
        "APP_PUBLIC_URL",
        "ALLOWED_HOSTS",
        "/webhook/intercom/<tenant_slug>",
        "/health",
        "/ready",
    ):
        assert required_snippet in runbook_text, (
            f"Runbook missing required instruction: {required_snippet}"
        )

    readme_text = DEPLOY_README_PATH.read_text(encoding="utf-8")
    assert "decisions/0013-vercel-render-neon-zero-cost-deployment.md" in readme_text
    assert "runbooks/vercel-render-neon.md" in readme_text
