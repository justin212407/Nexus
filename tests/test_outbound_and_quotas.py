"""Tests for Issue #44 Part 1: feature-flagged outbound delivery, receipts, and per-tenant quotas."""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import sqlite3
from datetime import timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from agents import dispatch_agent
from api import stream as stream_api
from api import webhook as webhook_api
from auth.passwords import hash_password
from auth.rate_limit import reset_auth_rate_limits
from auth.sessions import create_session, format_utc, utc_now
from config import settings
from db import ops
from db.control import get_control_session
from db.session import init_db
from integrations import outbound as outbound_mod
from integrations.outbound import (
    list_outbound_deliveries,
    send_intercom_internal_note,
    send_slack_escalation,
)
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from tenants.context import clear_tenant_context, tenant_context
from tenants.quotas import (
    TenantQuotaExceededError,
    check_and_record_webhook_quota,
    get_tenant_quota_limits,
    get_tenant_quota_usage,
)
from tenants.secrets import (
    InvalidTenantSettingsError,
    get_tenant_provider_settings,
    save_tenant_secret,
    update_tenant_provider_settings,
)
from tenants.service import create_tenant


def _make_ticket(ticket_id: str, email: str = "sarah@acme.test", body: str = "Checkout failed") -> TicketContext:
    return TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body=body,
        created_at=datetime.datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc),
        priority="urgent",
        tags=["billing"],
    )


def _make_brief(service: str = "CheckoutAPI") -> TechnicalBrief:
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=93,
        severity="high",
        affected_service=service,
        affected_users=140,
        summary="NullPointerException in checkout handler.",
        signals_used=["sentry", "deploy"],
        causal_chain=["11:55 - deploy a1b2c3", "11:58 - spike in 500s"],
        engineer_summary="Deploy a1b2c3 introduced a regression in checkout.",
        draft_customer_response="We have identified the issue and are rolling out a fix.",
        recommended_action="Roll back deploy a1b2c3.",
        linear_issue_id="LIN-404",
    )


def _create_user_session(tenant_id: str, email: str):
    now_str = format_utc(utc_now())
    user_id = f"usr_{tenant_id[-8:]}_{abs(hash(email)) % 100000}"
    pw_hash = hash_password("StrongTestPassword!2026")
    with get_control_session(immediate=True) as conn:
        conn.execute(
            """INSERT INTO users
               (id, tenant_id, email, password_hash, role, email_verified_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'owner', ?, ?, ?)""",
            (user_id, tenant_id, email, pw_hash, now_str, now_str, now_str),
        )
    return user_id, create_session(tenant_id, user_id)


def _webhook_body(ticket_id: str, email: str = "cust@example.test") -> bytes:
    payload = {
        "data": {
            "item": {
                "id": ticket_id,
                "user": {"email": email},
                "conversation_message": {"body": f"Help with {ticket_id}"},
                "created_at": "2026-03-01T12:00:00+00:00",
                "priority": "urgent",
                "tags": {"tags": [{"name": "billing"}]},
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture
def live_env(monkeypatch, tmp_path):
    """Isolated multi-tenant live environment with a valid 0600 master key."""
    clear_tenant_context()
    reset_auth_rate_limits()
    stream_api.subscribers_by_tenant.clear()
    monkeypatch.setattr(outbound_mod, "_http_transport", None)

    key_path = tmp_path / "master.key"
    key_path.write_text(
        f"{base64.b64encode(os.urandom(32)).decode('ascii')}\n",
        encoding="utf-8",
    )
    os.chmod(key_path, 0o600)

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", f"sqlite:///{tmp_path}/control.db")
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(key_path))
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
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", False)
    init_db()

    app = create_app()
    yield app

    stream_api.subscribers_by_tenant.clear()
    monkeypatch.setattr(outbound_mod, "_http_transport", None)
    reset_auth_rate_limits()
    clear_tenant_context()


def test_outbound_settings_validation_and_defaults(live_env):
    tenant, _ = create_tenant("flags-co", "Flags Co")

    # Defaults are strictly off and free-tier quotas apply.
    initial = get_tenant_provider_settings(tenant.id)
    assert initial.get("outbound_intercom_enabled") is None
    assert initial.get("outbound_slack_enabled") is None
    limits = get_tenant_quota_limits(tenant.id)
    assert limits.plan_tier == "free"
    assert limits.daily_webhook_limit == 250
    assert limits.monthly_ticket_limit == 1000
    assert limits.max_sse_connections == 25

    # Valid updates work and preserve types.
    updated = update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": False,
            "intercom_admin_id": "adm_42",
            "slack_channel": "#ops-alerts",
            "plan_tier": "pilot",
            "daily_webhook_limit": 400,
            "monthly_ticket_limit": 2000,
            "max_sse_connections": 12,
        },
    )
    assert updated["outbound_intercom_enabled"] is True
    assert updated["outbound_slack_enabled"] is False
    assert updated["intercom_admin_id"] == "adm_42"
    assert updated["slack_channel"] == "#ops-alerts"
    assert updated["plan_tier"] == "pilot"
    assert updated["daily_webhook_limit"] == 400
    assert updated["monthly_ticket_limit"] == 2000
    assert updated["max_sse_connections"] == 12

    effective = get_tenant_quota_limits(tenant.id)
    assert effective.plan_tier == "pilot"
    assert effective.daily_webhook_limit == 400
    assert effective.monthly_ticket_limit == 2000
    assert effective.max_sse_connections == 12

    # Clearing overrides falls back to pilot tier defaults.
    update_tenant_provider_settings(
        tenant.id,
        {
            "daily_webhook_limit": None,
            "monthly_ticket_limit": None,
            "max_sse_connections": None,
        },
    )
    pilot_defaults = get_tenant_quota_limits(tenant.id)
    assert pilot_defaults.plan_tier == "pilot"
    assert pilot_defaults.daily_webhook_limit == 1000
    assert pilot_defaults.monthly_ticket_limit == 5000
    assert pilot_defaults.max_sse_connections == 50

    # Invalid values are rejected.
    invalid_patches = [
        {"outbound_intercom_enabled": "true"},
        {"outbound_slack_enabled": 1},
        {"plan_tier": "enterprise"},
        {"daily_webhook_limit": 0},
        {"monthly_ticket_limit": -5},
        {"max_sse_connections": True},
        {"slack_channel": "bad channel with spaces"},
        {"intercom_admin_id": "../bad"},
    ]
    for bad in invalid_patches:
        with pytest.raises(InvalidTenantSettingsError):
            update_tenant_provider_settings(tenant.id, bad)


def test_outbound_intercom_and_slack_disabled_by_default_make_zero_http_calls(live_env):
    tenant, _ = create_tenant("default-off", "Default Off")
    save_tenant_secret(tenant.id, "intercom", "dG9rOmludGVyY29tLXNlY3JldC0xMjM=")
    save_tenant_secret(tenant.id, "slack", "slack-bot-test-token-1111111111-2222222222")

    calls: list[httpx.Request] = []

    def forbidden_transport(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("HTTP must never be called when outbound flags are disabled")

    transport = httpx.MockTransport(forbidden_transport)

    ic_receipt = send_intercom_internal_note(
        tenant.id,
        "tkt_101",
        "Internal note",
        transport=transport,
    )
    sl_receipt = send_slack_escalation(
        tenant.id,
        "tkt_101",
        "Escalation alert",
        transport=transport,
    )

    assert calls == []
    assert ic_receipt.status == "disabled"
    assert ic_receipt.channel == "intercom_note"
    assert sl_receipt.status == "disabled"
    assert sl_receipt.channel == "slack_escalation"

    # Dispatch agent in live mode also performs zero outbound calls when flags are off.
    with tenant_context(tenant.id):
        result = dispatch_agent.run_dispatch_agent(
            {"ticket": _make_ticket("tkt_101"), "brief": _make_brief()}
        )
    assert result == {"dispatched": False}
    assert calls == []

    # Verify disabled audit events were persisted.
    with get_control_session() as conn:
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_log WHERE tenant_id = ? ORDER BY created_at ASC",
                (tenant.id,),
            ).fetchall()
        ]
    assert "outbound.intercom_blocked_disabled" in actions
    assert "outbound.slack_blocked_disabled" in actions


def test_outbound_intercom_and_slack_delivery_when_enabled_stores_receipts_and_audit(
    live_env,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    tenant_a, _ = create_tenant("alpha-out", "Alpha Out")
    tenant_b, _ = create_tenant("beta-out", "Beta Out")

    intercom_secret = "dG9rOmFscGhhLWludGVyY29tLWxpdmUtdG9rZW4tOTk5"
    slack_secret = "slack-bot-test-token-9998887776-alpha"
    save_tenant_secret(tenant_a.id, "intercom", intercom_secret)
    save_tenant_secret(tenant_a.id, "slack", slack_secret)
    update_tenant_provider_settings(
        tenant_a.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": True,
            "intercom_admin_id": "admin_777",
            "slack_channel": "#alpha-incidents",
        },
    )

    captured: list[tuple[str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((str(request.url), dict(request.headers), body))
        if str(request.url) == "https://api.intercom.io/conversations/tkt_live_1/reply":
            assert request.headers["authorization"] == f"Bearer {intercom_secret}"
            assert body == {
                "message_type": "note",
                "type": "admin",
                "admin_id": "admin_777",
                "body": "Root cause isolated to deploy a1b2c3.",
            }
            return httpx.Response(
                200,
                json={
                    "type": "conversation",
                    "id": "tkt_live_1",
                    "conversation_parts": {
                        "conversation_parts": [{"id": "part_98765"}]
                    },
                },
            )
        if str(request.url) == "https://slack.com/api/chat.postMessage":
            assert request.headers["authorization"] == f"Bearer {slack_secret}"
            assert body == {
                "channel": "#alpha-incidents",
                "text": "Urgent escalation for tkt_live_1",
            }
            return httpx.Response(
                200,
                json={"ok": True, "channel": "C01ALPHA", "ts": "1740830400.000100"},
            )
        raise AssertionError(f"Unexpected URL: {request.url}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(outbound_mod, "_http_transport", transport)

    ic = send_intercom_internal_note(
        tenant_a.id,
        "tkt_live_1",
        "Root cause isolated to deploy a1b2c3.",
        actor_id="usr_reviewer_1",
        ip_address="203.0.113.10",
    )
    sl = send_slack_escalation(
        tenant_a.id,
        "tkt_live_1",
        "Urgent escalation for tkt_live_1",
        actor_id="usr_reviewer_1",
        ip_address="203.0.113.10",
    )

    assert len(captured) == 2
    assert ic.status == "sent"
    assert ic.external_id == "part_98765"
    assert ic.http_status == 200
    assert ic.error_message is None

    assert sl.status == "sent"
    assert sl.external_id == "1740830400.000100"
    assert sl.http_status == 200
    assert sl.destination == "#alpha-incidents"
    assert sl.error_message is None

    # Tenant A sees its 2 deliveries; Tenant B sees zero.
    deliveries_a = list_outbound_deliveries(tenant_a.id)
    assert len(deliveries_a) == 2
    assert {d["channel"] for d in deliveries_a} == {"intercom_note", "slack_escalation"}
    assert list_outbound_deliveries(tenant_b.id) == []

    # Audit log records both events with zero token leakage.
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json, actor_id, ip_address FROM audit_log WHERE tenant_id = ?",
            (tenant_a.id,),
        ).fetchall()
    actions = {row["action"] for row in audit_rows}
    assert "outbound.intercom_note_sent" in actions
    assert "outbound.slack_escalation_sent" in actions

    serialized_deliveries = json.dumps(deliveries_a)
    serialized_audit = " ".join(row["detail_json"] for row in audit_rows)
    for secret in (intercom_secret, slack_secret):
        assert secret not in serialized_deliveries
        assert secret not in serialized_audit
        assert secret not in caplog.text


def test_outbound_failures_redact_secrets_and_never_crash(live_env, caplog):
    caplog.set_level(logging.DEBUG)
    tenant, _ = create_tenant("fail-out", "Fail Out")

    intercom_secret = "dG9rOmZhaWwtaW50ZXJjb20tc2VjcmV0LTQ0NA=="
    slack_secret = "slack-bot-test-token-4444444444-fail"
    save_tenant_secret(tenant.id, "intercom", intercom_secret)
    save_tenant_secret(tenant.id, "slack", slack_secret)
    update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": True,
            "intercom_admin_id": "adm_1",
            "slack_channel": "#alerts",
        },
    )

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if "intercom" in str(request.url):
            # Upstream deliberately echoes token to verify redaction.
            return httpx.Response(
                401,
                json={
                    "errors": [
                        {"message": f"Unauthorized token {intercom_secret}"}
                    ]
                },
            )
        # Slack returns HTTP 200 with ok=false and echoed token.
        return httpx.Response(
            200,
            json={"ok": False, "error": f"invalid_auth for {slack_secret}"},
        )

    transport = httpx.MockTransport(failing_handler)
    ic = send_intercom_internal_note(
        tenant.id,
        "tkt_err_1",
        "Note text",
        transport=transport,
    )
    sl = send_slack_escalation(
        tenant.id,
        "tkt_err_1",
        "Alert text",
        transport=transport,
    )

    assert ic.status == "failed"
    assert ic.http_status == 401
    assert ic.external_id is None
    assert ic.error_message is not None
    assert "[REDACTED]" in ic.error_message
    assert intercom_secret not in ic.error_message

    assert sl.status == "failed"
    assert sl.http_status == 200
    assert sl.external_id is None
    assert sl.error_message is not None
    assert "invalid_auth" in sl.error_message
    assert slack_secret not in sl.error_message

    # Redirects and oversized bodies also fail cleanly without crashing.
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})

    ic_redir = send_intercom_internal_note(
        tenant.id,
        "tkt_err_2",
        "Note",
        transport=httpx.MockTransport(redirect_handler),
    )
    assert ic_redir.status == "failed"
    assert ic_redir.http_status == 302

    def huge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 80_000)

    sl_huge = send_slack_escalation(
        tenant.id,
        "tkt_err_3",
        "Alert",
        transport=httpx.MockTransport(huge_handler),
    )
    assert sl_huge.status == "failed"
    assert "maximum size limit" in (sl_huge.error_message or "")

    # Verify DB and audit log contain zero secret leaks.
    deliveries = list_outbound_deliveries(tenant.id)
    assert len(deliveries) == 4
    with get_control_session() as conn:
        audit_rows = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE tenant_id = ?",
            (tenant.id,),
        ).fetchall()
    actions = [row["action"] for row in audit_rows]
    assert "outbound.intercom_note_failed" in actions
    assert "outbound.slack_escalation_failed" in actions

    blob = json.dumps(deliveries) + " " + " ".join(r["detail_json"] for r in audit_rows) + " " + caplog.text
    assert intercom_secret not in blob
    assert slack_secret not in blob


def test_outbound_missing_secret_records_failed_receipt_without_http_call(live_env):
    tenant, _ = create_tenant("nosecret-out", "No Secret Out")
    update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": True,
        },
    )

    def forbidden_transport(request: httpx.Request) -> httpx.Response:
        raise AssertionError("HTTP must not be called when tenant secret is missing")

    transport = httpx.MockTransport(forbidden_transport)
    ic = send_intercom_internal_note(tenant.id, "tkt_nosec", "note", transport=transport)
    sl = send_slack_escalation(tenant.id, "tkt_nosec", "alert", transport=transport)

    assert ic.status == "failed"
    assert "not configured" in (ic.error_message or "")
    assert sl.status == "failed"
    assert "not configured" in (sl.error_message or "")

    deliveries = list_outbound_deliveries(tenant.id, ticket_id="tkt_nosec")
    assert len(deliveries) == 2
    assert all(d["status"] == "failed" for d in deliveries)


def test_review_action_endpoints_note_and_escalate_respect_flags_and_return_receipts(
    live_env,
    monkeypatch,
):
    app = live_env
    tenant, _ = create_tenant("review-co", "Review Co")
    _, session = _create_user_session(tenant.id, "owner@review.test")

    with tenant_context(tenant.id):
        ops.save_brief(_make_ticket("tkt_rev_1", "user@cust.test"), _make_brief())

    client = TestClient(app, base_url="https://review-co.example.com")
    client.cookies.set(settings.SESSION_COOKIE_NAME, session.raw_token)
    headers = {
        "Origin": "https://review-co.example.com",
        "X-CSRF-Token": session.csrf_token,
    }

    # With flags OFF by default: /tickets/config shows live_delivery=False and actions return 409.
    cfg_off = client.get("/tickets/config")
    assert cfg_off.status_code == 200
    assert cfg_off.json()["live_delivery"] is False
    assert cfg_off.json()["outbound_intercom_enabled"] is False
    assert cfg_off.json()["outbound_slack_enabled"] is False

    note_off = client.post(
        "/tickets/tkt_rev_1/note",
        json={
            "request_id": "req-note-disabled-1",
            "content": "Internal engineering analysis",
            "destination": "intercom:conversation:tkt_rev_1",
        },
        headers=headers,
    )
    assert note_off.status_code == 409

    esc_off = client.post(
        "/tickets/tkt_rev_1/escalate",
        json={
            "request_id": "req-esc-disabled-1",
            "content": "Escalating checkout failure",
            "destination": settings.SLACK_ESCALATION_CHANNEL,
        },
        headers=headers,
    )
    assert esc_off.status_code == 409

    # Enable both flags and configure secrets.
    ic_token = "dG9rOnJldmlldy1pbnRlcmNvbS10b2tlbi0xMjM="
    sl_token = "slack-bot-test-token-1231231231-review"
    save_tenant_secret(tenant.id, "intercom", ic_token)
    save_tenant_secret(tenant.id, "slack", sl_token)
    update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": True,
            "intercom_admin_id": "adm_rev",
            "slack_channel": "#review-escalations",
        },
    )

    cfg_on = client.get("/tickets/config")
    assert cfg_on.status_code == 200
    assert cfg_on.json()["live_delivery"] is True
    assert cfg_on.json()["outbound_intercom_enabled"] is True
    assert cfg_on.json()["outbound_slack_enabled"] is True
    assert cfg_on.json()["slack_channel"] == "#review-escalations"

    http_calls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(str(request.url))
        if "intercom" in str(request.url):
            return httpx.Response(200, json={"id": "ic_note_555"})
        return httpx.Response(200, json={"ok": True, "ts": "1740830999.000200"})

    monkeypatch.setattr(outbound_mod, "_http_transport", httpx.MockTransport(ok_handler))

    # Execute Intercom internal note and verify receipt + idempotent replay.
    note_payload = {
        "request_id": "req-note-live-001",
        "content": "Investigated root cause in PaymentService.",
        "destination": "intercom:conversation:tkt_rev_1",
    }
    note_resp = client.post("/tickets/tkt_rev_1/note", json=note_payload, headers=headers)
    assert note_resp.status_code == 200, note_resp.text
    note_json = note_resp.json()
    assert note_json["status"] == "sent"
    assert note_json["delivery"]["status"] == "sent"
    assert note_json["delivery"]["external_id"] == "ic_note_555"
    assert note_json["action"]["action"] == "note"

    # Replaying the exact request_id must NOT fire another HTTP call.
    replay_resp = client.post("/tickets/tkt_rev_1/note", json=note_payload, headers=headers)
    assert replay_resp.status_code == 200
    assert len(http_calls) == 1

    # Execute Slack escalation and verify receipt.
    esc_payload = {
        "request_id": "req-esc-live-001",
        "content": "High-severity checkout failure affecting 140 users.",
        "destination": "#review-escalations",
    }
    esc_resp = client.post("/tickets/tkt_rev_1/escalate", json=esc_payload, headers=headers)
    assert esc_resp.status_code == 200, esc_resp.text
    esc_json = esc_resp.json()
    assert esc_json["status"] == "sent"
    assert esc_json["delivery"]["status"] == "sent"
    assert esc_json["delivery"]["external_id"] == "1740830999.000200"
    assert esc_json["delivery"]["destination"] == "#review-escalations"
    assert len(http_calls) == 2

    # Failed upstream returns visible redacted failure receipt (HTTP 502), never leaking token.
    def fail_slack(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"ok": False, "error": f"boom {sl_token}"})

    monkeypatch.setattr(outbound_mod, "_http_transport", httpx.MockTransport(fail_slack))
    fail_resp = client.post(
        "/tickets/tkt_rev_1/escalate",
        json={
            "request_id": "req-esc-live-fail-2",
            "content": "Retry escalation",
            "destination": "#review-escalations",
        },
        headers=headers,
    )
    assert fail_resp.status_code == 502
    fail_json = fail_resp.json()
    assert fail_json["status"] == "failed"
    assert fail_json["delivery"]["status"] == "failed"
    assert fail_json["delivery"]["http_status"] == 500
    assert sl_token not in fail_resp.text


def test_dispatch_agent_live_mode_respects_tenant_flags(live_env, monkeypatch):
    tenant, _ = create_tenant("dispatch-live", "Dispatch Live")
    save_tenant_secret(tenant.id, "intercom", "dG9rOmRpc3BhdGNoLWludGVyY29tLXRva2Vu")
    save_tenant_secret(tenant.id, "slack", "slack-bot-test-token-7777777777-dispatch")
    update_tenant_provider_settings(
        tenant.id,
        {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": True,
            "intercom_admin_id": "adm_disp",
            "slack_channel": "#dispatch-alerts",
        },
    )

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "intercom" in str(request.url):
            return httpx.Response(200, json={"id": "ic_disp_1"})
        return httpx.Response(200, json={"ok": True, "ts": "1740831111.000300"})

    monkeypatch.setattr(outbound_mod, "_http_transport", httpx.MockTransport(handler))

    with tenant_context(tenant.id):
        result = dispatch_agent.run_dispatch_agent(
            {"ticket": _make_ticket("tkt_disp_1"), "brief": _make_brief()}
        )
    assert result == {"dispatched": True}
    assert len(seen_urls) == 2

    # Flipping DEMO_MODE=True disables live outbound dispatch even if flags are True.
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    seen_urls.clear()
    with tenant_context(tenant.id):
        demo_result = dispatch_agent.run_dispatch_agent(
            {"ticket": _make_ticket("tkt_disp_2"), "brief": _make_brief()}
        )
    assert demo_result == {"dispatched": False}
    assert seen_urls == []


def test_webhook_daily_and_monthly_quotas_isolate_tenants_and_ignore_bad_sig_and_dups(
    live_env,
):
    app = live_env
    tenant_a, _ = create_tenant("quota-a", "Quota A")
    tenant_b, _ = create_tenant("quota-b", "Quota B")

    secret_a = "whsec_quota_alpha_signing_secret_1111"
    secret_b = "whsec_quota_beta_signing_secret_2222"
    save_tenant_secret(tenant_a.id, "intercom_webhook", secret_a)
    save_tenant_secret(tenant_b.id, "intercom_webhook", secret_b)

    # Tenant A gets a tight daily webhook limit of 2; Tenant B keeps default (250).
    update_tenant_provider_settings(
        tenant_a.id,
        {"daily_webhook_limit": 2, "monthly_ticket_limit": 10},
    )

    client_a = TestClient(app, base_url="https://quota-a.example.com")
    client_b = TestClient(app, base_url="https://quota-b.example.com")

    # 1. Bad signatures must NEVER consume quota.
    for idx in range(5):
        body = _webhook_body(f"tkt_badsig_{idx}")
        resp = client_a.post(
            "/webhook/intercom",
            content=body,
            headers={"X-Hub-Signature-256": "sha256=invalid"},
        )
        assert resp.status_code == 401
    assert get_tenant_quota_usage(tenant_a.id) == {
        "daily_webhooks": 0,
        "monthly_tickets": 0,
    }

    # 2. Valid webhook #1 succeeds and consumes 1 quota unit.
    body_1 = _webhook_body("tkt_q_1")
    r1 = client_a.post(
        "/webhook/intercom",
        content=body_1,
        headers={"X-Hub-Signature-256": _sign(body_1, secret_a)},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "queued"

    # 3. Duplicate webhook for tkt_q_1 (still queued in jobs) must NOT burn quota!
    for _ in range(3):
        dup = client_a.post(
            "/webhook/intercom",
            content=body_1,
            headers={"X-Hub-Signature-256": _sign(body_1, secret_a)},
        )
        assert dup.status_code == 200
        assert dup.json()["status"] == "duplicate_ignored"
    assert get_tenant_quota_usage(tenant_a.id) == {
        "daily_webhooks": 1,
        "monthly_tickets": 1,
    }

    # 4. Already-processed ticket in tenant incidents DB must NOT burn quota!
    with tenant_context(tenant_a.id):
        ops.save_brief(_make_ticket("tkt_already_done"), _make_brief())
    body_done = _webhook_body("tkt_already_done")
    done_resp = client_a.post(
        "/webhook/intercom",
        content=body_done,
        headers={"X-Hub-Signature-256": _sign(body_done, secret_a)},
    )
    assert done_resp.status_code == 200
    assert done_resp.json()["status"] == "already_processed"
    assert get_tenant_quota_usage(tenant_a.id) == {
        "daily_webhooks": 1,
        "monthly_tickets": 1,
    }

    # 5. Valid webhook #2 hits limit (2/2).
    body_2 = _webhook_body("tkt_q_2")
    r2 = client_a.post(
        "/webhook/intercom",
        content=body_2,
        headers={"X-Hub-Signature-256": _sign(body_2, secret_a)},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "queued"

    # 6. Valid webhook #3 on Tenant A is rejected with 429 + Retry-After!
    body_3 = _webhook_body("tkt_q_3")
    r3 = client_a.post(
        "/webhook/intercom",
        content=body_3,
        headers={"X-Hub-Signature-256": _sign(body_3, secret_a)},
    )
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1
    assert "Daily webhook quota exceeded" in r3.json()["detail"]

    # 7. Tenant B is completely unaffected!
    body_b = _webhook_body("tkt_b_1")
    rb = client_b.post(
        "/webhook/intercom",
        content=body_b,
        headers={"X-Hub-Signature-256": _sign(body_b, secret_b)},
    )
    assert rb.status_code == 200
    assert rb.json()["status"] == "queued"

    # 8. Monthly ticket quota enforcement (raise daily limit above monthly limit).
    update_tenant_provider_settings(
        tenant_a.id,
        {"daily_webhook_limit": 50, "monthly_ticket_limit": 2},
    )
    r3_monthly = client_a.post(
        "/webhook/intercom",
        content=body_3,
        headers={"X-Hub-Signature-256": _sign(body_3, secret_a)},
    )
    assert r3_monthly.status_code == 429
    assert int(r3_monthly.headers["retry-after"]) >= 1
    assert "Monthly ticket quota exceeded" in r3_monthly.json()["detail"]


def test_quota_rolling_window_ignores_expired_events(live_env):
    tenant, _ = create_tenant("rolling-co", "Rolling Co")
    update_tenant_provider_settings(
        tenant.id,
        {"daily_webhook_limit": 1, "monthly_ticket_limit": 2},
    )

    now = datetime.datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Record one event 25 hours ago (outside 24h daily window, inside 30d monthly window).
    check_and_record_webhook_quota(
        tenant.id,
        "tkt_old_day",
        now=now - timedelta(hours=25),
    )
    usage = get_tenant_quota_usage(tenant.id, now=now)
    assert usage == {"daily_webhooks": 0, "monthly_tickets": 1}

    # New event at `now` succeeds (daily 1/1, monthly 2/2).
    res = check_and_record_webhook_quota(tenant.id, "tkt_now_1", now=now)
    assert res.daily_webhooks == 1
    assert res.monthly_tickets == 2

    # Another event at `now` fails daily limit.
    with pytest.raises(TenantQuotaExceededError) as exc_info:
        check_and_record_webhook_quota(tenant.id, "tkt_now_2", now=now)
    assert exc_info.value.metric == "webhook"

    # 31 days later, both old events have expired out of the monthly window.
    future = now + timedelta(days=31)
    assert get_tenant_quota_usage(tenant.id, now=future) == {
        "daily_webhooks": 0,
        "monthly_tickets": 0,
    }


@pytest.mark.asyncio
async def test_sse_connection_quota_enforced_per_tenant_without_affecting_others(live_env):
    from auth.sessions import validate_session_token

    app = live_env
    tenant_a, _ = create_tenant("sse-a", "SSE A")
    tenant_b, _ = create_tenant("sse-b", "SSE B")

    _, session_a = _create_user_session(tenant_a.id, "a@sse-a.test")
    _, session_b = _create_user_session(tenant_b.id, "b@sse-b.test")
    auth_session_a = validate_session_token(
        session_a.raw_token, expected_tenant_id=tenant_a.id
    )
    auth_session_b = validate_session_token(
        session_b.raw_token, expected_tenant_id=tenant_b.id
    )
    assert auth_session_a is not None
    assert auth_session_b is not None

    update_tenant_provider_settings(tenant_a.id, {"max_sse_connections": 2})
    update_tenant_provider_settings(tenant_b.id, {"max_sse_connections": 2})

    # Open 2 active SSE streams for Tenant A.
    gen_a1 = stream_api.event_generator(tenant_id=tenant_a.id)
    gen_a2 = stream_api.event_generator(tenant_id=tenant_a.id)
    assert await gen_a1.__anext__() == ": connected\n\n"
    assert await gen_a2.__anext__() == ": connected\n\n"
    assert stream_api.active_sse_connection_count(tenant_a.id) == 2

    try:
        # 3rd HTTP GET /stream for Tenant A MUST be rejected with HTTP 429 + Retry-After.
        client_a = TestClient(app, base_url="https://sse-a.example.com")
        client_a.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
        rejected = client_a.get("/stream")
        assert rejected.status_code == 429
        assert rejected.headers["retry-after"] == "30"

        # Tenant B is NOT blocked and streams SSE cleanly!
        resp_b = await stream_api.stream(session=auth_session_b)
        assert resp_b.media_type == "text/event-stream"
        first_b = await asyncio.wait_for(resp_b.body_iterator.__anext__(), timeout=1)
        assert first_b == ": connected\n\n"
        await resp_b.body_iterator.aclose()

        # Closing one of Tenant A's streams restores capacity immediately.
        await gen_a1.aclose()
        assert stream_api.active_sse_connection_count(tenant_a.id) == 1
        resp_a_ok = await stream_api.stream(session=auth_session_a)
        assert resp_a_ok.media_type == "text/event-stream"
        first_a = await asyncio.wait_for(resp_a_ok.body_iterator.__anext__(), timeout=1)
        assert first_a == ": connected\n\n"
        await resp_a_ok.body_iterator.aclose()
    finally:
        await gen_a1.aclose()
        await gen_a2.aclose()

    assert stream_api.active_sse_connection_count(tenant_a.id) == 0
    assert stream_api.active_sse_connection_count(tenant_b.id) == 0


@pytest.mark.asyncio
async def test_tenant_usage_endpoint_is_authenticated_and_strictly_tenant_scoped(
    live_env,
    monkeypatch,
):
    app = live_env
    tenant_a, _ = create_tenant("usage-a", "Usage A")
    tenant_b, _ = create_tenant("usage-b", "Usage B")
    _, session_a = _create_user_session(tenant_a.id, "owner@usage-a.test")
    _, session_b = _create_user_session(tenant_b.id, "owner@usage-b.test")

    update_tenant_provider_settings(
        tenant_a.id,
        {
            "plan_tier": "pro",
            "daily_webhook_limit": 500,
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": False,
            "intercom_admin_id": "adm_a",
        },
    )
    save_tenant_secret(tenant_a.id, "intercom", "dG9rOnVzYWdlLWEtaW50ZXJjb20tMTIz")
    save_tenant_secret(tenant_b.id, "slack", "slack-bot-test-token-2222222222-usage-b")
    update_tenant_provider_settings(
        tenant_b.id,
        {
            "outbound_slack_enabled": True,
            "slack_channel": "#beta-only",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "intercom" in str(request.url):
            return httpx.Response(200, json={"id": "ic_usage_a_1"})
        return httpx.Response(200, json={"ok": True, "ts": "1740832222.000400"})

    monkeypatch.setattr(outbound_mod, "_http_transport", httpx.MockTransport(handler))

    # Record usage and deliveries for both tenants.
    check_and_record_webhook_quota(tenant_a.id, "tkt_a_1")
    check_and_record_webhook_quota(tenant_a.id, "tkt_a_2")
    check_and_record_webhook_quota(tenant_b.id, "tkt_b_1")

    send_intercom_internal_note(tenant_a.id, "tkt_a_1", "Tenant A note")
    send_slack_escalation(tenant_b.id, "tkt_b_1", "Tenant B escalation")

    # Open 1 SSE stream for Tenant A.
    gen_a = stream_api.event_generator(tenant_id=tenant_a.id)
    await gen_a.__anext__()

    try:
        # Unauthenticated -> 401.
        anon = TestClient(app, base_url="https://usage-a.example.com")
        assert anon.get("/tenant/usage").status_code == 401

        # Cross-tenant cookie -> 401.
        cross = TestClient(app, base_url="https://usage-b.example.com")
        cross.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
        assert cross.get("/tenant/usage").status_code == 401

        # Authenticated Tenant A sees ONLY Tenant A's plan, usage, flags, and receipts.
        client_a = TestClient(app, base_url="https://usage-a.example.com")
        client_a.cookies.set(settings.SESSION_COOKIE_NAME, session_a.raw_token)
        resp_a = client_a.get("/tenant/usage")
        assert resp_a.status_code == 200, resp_a.text
        data_a = resp_a.json()
        assert data_a["tenant_id"] == tenant_a.id
        assert data_a["plan_tier"] == "pro"
        assert data_a["limits"] == {
            "daily_webhook_limit": 500,
            "monthly_ticket_limit": 25000,
            "max_sse_connections": 100,
        }
        assert data_a["usage"] == {
            "daily_webhooks": 2,
            "monthly_tickets": 2,
            "active_sse_connections": 1,
        }
        assert data_a["feature_flags"] == {
            "outbound_intercom_enabled": True,
            "outbound_slack_enabled": False,
        }
        assert len(data_a["outbound_deliveries"]) == 1
        assert data_a["outbound_deliveries"][0]["ticket_id"] == "tkt_a_1"
        assert data_a["outbound_deliveries"][0]["external_id"] == "ic_usage_a_1"
        assert "tkt_b_1" not in resp_a.text
        assert "#beta-only" not in resp_a.text

        # Authenticated Tenant B sees ONLY Tenant B's data.
        client_b = TestClient(app, base_url="https://usage-b.example.com")
        client_b.cookies.set(settings.SESSION_COOKIE_NAME, session_b.raw_token)
        resp_b = client_b.get("/tenant/usage")
        assert resp_b.status_code == 200, resp_b.text
        data_b = resp_b.json()
        assert data_b["tenant_id"] == tenant_b.id
        assert data_b["plan_tier"] == "free"
        assert data_b["usage"] == {
            "daily_webhooks": 1,
            "monthly_tickets": 1,
            "active_sse_connections": 0,
        }
        assert data_b["feature_flags"] == {
            "outbound_intercom_enabled": False,
            "outbound_slack_enabled": True,
        }
        assert len(data_b["outbound_deliveries"]) == 1
        assert data_b["outbound_deliveries"][0]["ticket_id"] == "tkt_b_1"
        assert data_b["outbound_deliveries"][0]["external_id"] == "1740832222.000400"
        assert "tkt_a_1" not in resp_b.text
    finally:
        await gen_a.aclose()
