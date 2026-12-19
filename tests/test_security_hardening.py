import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import webhook
from config import settings
from db.session import init_db
from main import create_app
from security import health as readiness
from security.logging import redact_text

FIXTURES = Path(__file__).resolve().parents[1] / "mock_data"


def configure(monkeypatch, tmp_path, **overrides):
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/nexus.db")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "testserver")
    for name, value in overrides.items():
        monkeypatch.setattr(settings, name, value)
    init_db()


def test_production_rejects_demo_bypass_even_with_local_flag(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=True,
        BASE_DOMAIN="example.com",
        LOCAL_DEV_BYPASS=True,
        DEMO_MODE=True,
        INTERCOM_WEBHOOK_SECRET="production-secret",
    )
    client = TestClient(create_app())
    body = (FIXTURES / "ticket_checkout.json").read_text()

    response = client.post(
        "/webhook/intercom",
        data=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 401


def test_local_demo_bypass_requires_explicit_flag(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=False,
        BASE_DOMAIN="",
        LOCAL_DEV_BYPASS=False,
        DEMO_MODE=True,
    )
    client = TestClient(create_app())
    body = (FIXTURES / "ticket_checkout.json").read_text()

    response = client.post(
        "/webhook/intercom",
        data=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 401


def test_local_demo_bypass_works_only_when_enabled(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=False,
        BASE_DOMAIN="",
        LOCAL_DEV_BYPASS=True,
        DEMO_MODE=True,
    )
    captured = {}

    def fake_add_task(self, func, *args, **kwargs):
        captured["func"] = func
        captured["args"] = args

    monkeypatch.setattr(webhook.BackgroundTasks, "add_task", fake_add_task)
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    client = TestClient(create_app())
    body = (FIXTURES / "ticket_checkout.json").read_text()

    response = client.post(
        "/webhook/intercom",
        data=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert captured["func"] is webhook.run_pipeline


def test_production_rejects_demo_secret(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=True,
        BASE_DOMAIN="example.com",
        LOCAL_DEV_BYPASS=False,
        DEMO_MODE=False,
        INTERCOM_WEBHOOK_SECRET="demo_secret",
    )
    client = TestClient(create_app())
    body = (FIXTURES / "ticket_checkout.json").read_text()

    response = client.post(
        "/webhook/intercom",
        data=body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef"},
    )

    assert response.status_code == 401


def test_unknown_host_returns_404_before_routing(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, PRODUCTION_MODE=False)
    client = TestClient(create_app(), base_url="http://evil.example")

    response = client.get("/health")

    assert response.status_code == 404
    assert "access-control-allow-origin" not in response.headers


def test_security_headers_are_present(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=True,
        BASE_DOMAIN="example.com",
    )
    client = TestClient(create_app())

    response = client.get("/health")

    assert response.status_code == 200
    assert response.headers["strict-transport-security"].startswith("max-age=31536000")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert response.headers["x-frame-options"] == "DENY"
    assert "camera=()" in response.headers["permissions-policy"]
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["x-request-id"]


def test_docs_are_disabled_in_production(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=True,
        BASE_DOMAIN="example.com",
        DOCS_ENABLED=True,
    )
    app = create_app()
    client = TestClient(app)

    assert app.openapi_url is None
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_cors_is_not_wildcard_by_default(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    client = TestClient(create_app())

    response = client.get(
        "/health",
        headers={"Origin": "https://evil.example"},
    )

    assert "access-control-allow-origin" not in response.headers


def test_cors_allows_only_explicit_origins(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        CORS_ALLOW_ORIGINS="https://app.example.com",
    )
    client = TestClient(create_app())

    response = client.get(
        "/health",
        headers={"Origin": "https://app.example.com"},
    )

    assert response.headers["access-control-allow-origin"] == "https://app.example.com"


def test_cors_wildcard_is_rejected(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, CORS_ALLOW_ORIGINS="*")

    with pytest.raises(ValueError, match="must not contain"):
        create_app()


def test_wildcard_allowed_hosts_is_rejected_in_production(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        PRODUCTION_MODE=True,
        BASE_DOMAIN="example.com",
        ALLOWED_HOSTS="*",
    )

    with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
        create_app()


def test_oversized_body_is_rejected(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, MAX_REQUEST_BYTES=10)
    client = TestClient(create_app())

    response = client.post(
        "/webhook/intercom",
        content=b"x" * 100,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413


def test_rate_limit_returns_429_with_retry_after(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_PER_MINUTE=1,
        WEBHOOK_RATE_LIMIT_PER_MINUTE=1,
    )
    client = TestClient(create_app())

    first = client.get("/history")
    second = client.get("/history")

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["retry-after"].isdigit()


def test_rate_limit_skips_readiness(monkeypatch, tmp_path):
    configure(
        monkeypatch,
        tmp_path,
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_PER_MINUTE=1,
        WEBHOOK_RATE_LIMIT_PER_MINUTE=1,
        READY_MIN_FREE_BYTES=1,
    )
    client = TestClient(create_app())

    for _ in range(3):
        assert client.get("/ready").status_code == 200


def test_ready_reports_dependencies(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, READY_MIN_FREE_BYTES=1)
    client = TestClient(create_app())

    response = client.get("/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["checks"]["database"]["ok"] is True
    assert payload["checks"]["worker"] == {"ok": True, "detail": "inline"}
    assert "path" not in json.dumps(payload).lower()


def test_ready_returns_503_when_disk_check_fails(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, READY_MIN_FREE_BYTES=1)
    monkeypatch.setattr(readiness, "check_disk_space", lambda: (False, "forced"))

    response = TestClient(create_app()).get("/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["checks"]["disk_space"]["detail"] == "forced"


def test_logs_redact_tokens_and_emails():
    text = "Authorization: Bearer sk-abcdefgh12345678 email sarah.chen@example.com"

    redacted = redact_text(text)

    assert "sk-abcdefgh12345678" not in redacted
    assert "sarah.chen@example.com" not in redacted
    assert "[REDACTED_EMAIL]" in redacted


def test_request_id_is_echoed_or_generated(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    client = TestClient(create_app())

    echoed = client.get("/health", headers={"X-Request-ID": "request-123"})
    generated = client.get("/health", headers={"X-Request-ID": "bad request id"})

    assert echoed.headers["x-request-id"] == "request-123"
    assert generated.headers["x-request-id"] != "bad request id"
    assert len(generated.headers["x-request-id"]) == 32
