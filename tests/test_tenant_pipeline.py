"""Comprehensive multi-tenant pipeline, direct provider adapter, and LLM factory tests (Issue #38)."""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import logging
import os
import socket

import httpx
import pytest

from agents import coral_agent, signal_agent, synthesis_agent
from agents.synthesis_agent import TenantLLMError
from api import webhook
from config import settings
from db import ops as db_ops
from db.session import init_db
from integrations import providers
from integrations.providers import (
    SIGNAL_COLUMNS,
    TenantConfigurationError,
    TenantProviderError,
    fetch_signal_rows,
    load_tenant_config,
)
from models.ticket import TicketContext
from pipeline.graph import nexus_graph
from pipeline.state import TenantConfig
from tenants.context import clear_tenant_context, tenant_context
from tenants.secrets import save_tenant_secret, update_tenant_provider_settings
from tenants.service import create_tenant
from tests.coral_contract import CANONICAL_CORAL_ALIASES


def _make_ticket(
    ticket_id: str,
    email: str = "customer@example.com",
    body: str = "Checkout failed with 500 error",
    created_at: datetime.datetime | None = None,
) -> TicketContext:
    return TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body=body,
        created_at=created_at or datetime.datetime(2025, 5, 10, 14, 38, 0),
        priority="urgent",
        tags=["checkout"],
    )


def _brief_payload(
    *,
    service: str,
    summary: str,
    confidence_pct: int = 88,
    root_cause: str = "known_bug",
    signals_used: list[str] | None = None,
) -> dict:
    return {
        "root_cause": root_cause,
        "confidence_pct": confidence_pct,
        "severity": "high",
        "affected_service": service,
        "affected_users": 142,
        "summary": summary,
        "signals_used": signals_used if signals_used is not None else ["sentry", "deploy"],
        "causal_chain": [
            "14:18 - Production deploy pushed",
            "14:21 - Sentry captured unhandled error",
        ],
        "engineer_summary": f"{summary} Correlated with latest production deploy.",
        "draft_customer_response": (
            "We are aware of the issue you ran into and our engineering team is "
            "actively resolving it. We will update you shortly."
        ),
        "recommended_action": f"Inspect and roll back recent changes in {service}.",
        "linear_issue_id": None,
    }


def _anthropic_http_response(brief_dict: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "msg_test_001",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-20250514",
            "content": [{"type": "text", "text": json.dumps(brief_dict)}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 120},
        },
    )


def _openai_http_response(brief_dict: dict, model: str = "openai/gpt-4o-mini") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl_test_001",
            "object": "chat.completion",
            "created": 1746887880,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(brief_dict),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 120, "total_tokens": 220},
        },
    )


@pytest.fixture
def live_mt_env(monkeypatch, tmp_path):
    """Isolated live-mode multi-tenant environment with encrypted secret store and sentinel globals."""
    clear_tenant_context()
    webhook.active_ticket_runs.clear()

    master_key_bytes = os.urandom(32)
    master_key_path = tmp_path / "master.key"
    master_key_path.write_text(
        f"{base64.b64encode(master_key_bytes).decode('ascii')}\n",
        encoding="utf-8",
    )
    os.chmod(master_key_path, 0o600)

    monkeypatch.setattr(
        settings,
        "CONTROL_DATABASE_URL",
        f"sqlite:///{tmp_path}/control.db",
    )
    monkeypatch.setattr(settings, "TENANTS_DATA_DIR", str(tmp_path / "tenants"))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(settings, "NEXUS_MASTER_KEY_FILE", str(master_key_path))
    monkeypatch.setattr(settings, "ENFORCE_KEY_FILE_PERMISSIONS", True)
    monkeypatch.setattr(settings, "DEMO_MODE", False)
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)

    # Plant sentinel values in all legacy global env settings to prove live runs never read them.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-GLOBAL-SENTINEL-NEVER-USE")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-GLOBAL-SENTINEL-NEVER-USE")
    monkeypatch.setattr(settings, "INTERCOM_TOKEN", "ic-GLOBAL-SENTINEL-NEVER-USE")
    monkeypatch.setattr(settings, "INTERCOM_ACCESS_TOKEN", "ic-GLOBAL-SENTINEL-NEVER-USE")
    monkeypatch.setattr(settings, "SENTRY_ORG_SLUG", "global-sentinel-org")
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "ghp_GLOBALSENTINELNEVERUSE999")

    # Fast deterministic retries for tests.
    monkeypatch.setattr(providers, "_sleep", lambda seconds: None)
    monkeypatch.setattr(synthesis_agent, "_sleep", lambda seconds: None)
    monkeypatch.setattr(providers, "_http_transport", None)
    monkeypatch.setattr(synthesis_agent, "_http_transport", None)

    init_db()
    yield tmp_path

    monkeypatch.setattr(providers, "_http_transport", None)
    monkeypatch.setattr(synthesis_agent, "_http_transport", None)
    webhook.active_ticket_runs.clear()
    clear_tenant_context()


def _provision_tenant(
    slug: str,
    display_name: str,
    *,
    llm_provider: str,
    llm_model: str,
    llm_api_key: str,
    llm_base_url: str | None = None,
    intercom_token: str | None = None,
    sentry_token: str | None = None,
    sentry_org: str | None = None,
    github_token: str | None = None,
    github_repo: str | None = None,
):
    tenant, _ = create_tenant(slug, display_name)
    settings_patch = {
        "llm_provider": llm_provider,
        "llm_model": llm_model,
        "llm_base_url": llm_base_url,
        "sentry_org": sentry_org,
        "github_repo": github_repo,
    }
    update_tenant_provider_settings(tenant.id, settings_patch)
    save_tenant_secret(tenant.id, "llm", llm_api_key)
    if intercom_token:
        save_tenant_secret(tenant.id, "intercom", intercom_token)
    if sentry_token:
        save_tenant_secret(tenant.id, "sentry", sentry_token)
    if github_token:
        save_tenant_secret(tenant.id, "github", github_token)
    return tenant


def test_tenant_config_repr_and_str_mask_all_secrets():
    cfg = TenantConfig(
        tenant_id="ten_acme",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-super-secret-llm-key",
        llm_base_url=None,
        intercom_token="ic_secret_intercom_token_123",
        sentry_token="sntrys_secret_sentry_token_456",
        sentry_org="acme-sentry",
        github_token="ghp_secretGithubToken7890",
        github_repo="acme/payments",
    )

    rendered_repr = repr(cfg)
    rendered_str = str(cfg)

    for secret in (
        "sk-ant-super-secret-llm-key",
        "ic_secret_intercom_token_123",
        "sntrys_secret_sentry_token_456",
        "ghp_secretGithubToken7890",
    ):
        assert secret not in rendered_repr
        assert secret not in rendered_str

    assert "llm_api_key='[REDACTED]'" in rendered_repr
    assert "intercom_token='[REDACTED]'" in rendered_repr
    assert "sentry_token='[REDACTED]'" in rendered_repr
    assert "github_token='[REDACTED]'" in rendered_repr
    assert "acme-sentry" in rendered_repr
    assert "acme/payments" in rendered_repr

    minimal = TenantConfig(
        tenant_id="ten_min",
        llm_provider="openrouter",
        llm_model="openai/gpt-4o-mini",
        llm_api_key="sk-or-secret-only",
    )
    assert "sk-or-secret-only" not in repr(minimal)
    assert "intercom_token=None" in repr(minimal)
    assert "sentry_token=None" in repr(minimal)
    assert "github_token=None" in repr(minimal)


def test_synthesis_agent_has_no_import_time_global_client():
    assert not hasattr(synthesis_agent, "client")
    assert not hasattr(synthesis_agent, "USE_OPENROUTER")
    assert not hasattr(synthesis_agent, "MODEL")


def test_signal_columns_match_canonical_contract_and_direct_mode_omits_slack_linear():
    assert set(SIGNAL_COLUMNS) == set(CANONICAL_CORAL_ALIASES)

    cfg = TenantConfig(
        tenant_id="ten_contract",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-contract-key",
        intercom_token="ic-contract-token",
        sentry_token="sentry-contract-token",
        sentry_org="contract-org",
        github_token="ghp_contractToken1234",
        github_repo="contract/app",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.intercom.io/conversations/tkt-contract-1":
            return httpx.Response(200, json={"id": "tkt-contract-1", "state": "open"})
        if url.startswith("https://sentry.io/api/0/organizations/contract-org/issues/"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "999",
                        "shortId": "CONTRACT-42",
                        "title": "TimeoutError in billing",
                        "culprit": "billing/charge.py:submit",
                        "level": "error",
                        "count": "55",
                        "firstSeen": "2025-05-10T14:21:00Z",
                        "lastSeen": "2025-05-10T14:35:00Z",
                        "userCount": 19,
                    }
                ],
            )
        if url.startswith("https://api.github.com/repos/contract/app/deployments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "deadbeef1234",
                        "created_at": "2025-05-10T14:18:00Z",
                        "description": "deploy billing v2",
                        "environment": "production",
                    }
                ],
            )
        raise AssertionError(f"Unexpected request URL: {url}")

    ticket = _make_ticket("tkt-contract-1")
    rows = fetch_signal_rows(cfg, ticket, transport=httpx.MockTransport(handler))

    assert len(rows) == 1
    row = rows[0]
    assert set(row.keys()) == set(SIGNAL_COLUMNS)
    assert row["sentry_issue_id"] == "CONTRACT-42"
    assert row["error_occurrences"] == 55
    assert row["affected_users"] == 19
    assert row["deploy_sha"] == "deadbeef1234"
    assert row["deploy_description"] == "deploy billing v2"

    # Slack and Linear MUST be None in direct live mode.
    for col in (
        "slack_thread_ts",
        "slack_message",
        "slack_author",
        "slack_channel",
        "linear_issue_id",
        "linear_title",
        "linear_status",
        "linear_assignee",
    ):
        assert row[col] is None

    # Signal agent maps Sentry + GitHub deploy (including Z timestamp vs naive ticket time)
    # and reports Slack/Linear as not found.
    signals = signal_agent.run_signal_agent(
        {
            "ticket": ticket,
            "result_set": rows,
            "tenant_config": cfg,
            "sentry_signal": None,
            "slack_signal": None,
            "deploy_signal": None,
            "linear_signal": None,
            "brief": None,
            "dispatched": False,
            "pattern_match": None,
        }
    )
    assert signals["sentry_signal"].found is True
    assert signals["sentry_signal"].issue_id == "CONTRACT-42"
    assert signals["deploy_signal"].found is True
    assert signals["deploy_signal"].deploy_sha == "deadbeef1234"
    assert signals["deploy_signal"].minutes_before_ticket == 20
    assert signals["slack_signal"].found is False
    assert signals["linear_signal"].found is False


def test_github_adapter_does_not_fabricate_deploy_from_commits_and_filters_env_and_window():
    cfg = TenantConfig(
        tenant_id="ten_deploys",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-key",
        github_token="ghp_deployToken12345",
        github_repo="acme/service",
    )
    ticket = _make_ticket(
        "tkt-deploys",
        created_at=datetime.datetime(2025, 5, 10, 14, 38, 0),
    )

    # 1) Empty /deployments must NOT fall back to /commits and must produce DeploySignal(found=False).
    seen_urls: list[str] = []

    def empty_deployments_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "/deployments" in str(request.url):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected fallback request: {request.url}")

    rows = fetch_signal_rows(
        cfg,
        ticket,
        transport=httpx.MockTransport(empty_deployments_handler),
    )
    assert len(rows) == 1
    assert set(rows[0].keys()) == set(SIGNAL_COLUMNS)
    assert rows[0]["deploy_sha"] is None
    assert rows[0]["deploy_time"] is None
    assert len(seen_urls) == 1
    assert "/deployments" in seen_urls[0]

    signals = signal_agent.run_signal_agent(
        {
            "ticket": ticket,
            "result_set": rows,
            "tenant_config": cfg,
            "sentry_signal": None,
            "slack_signal": None,
            "deploy_signal": None,
            "linear_signal": None,
            "brief": None,
            "dispatched": False,
            "pattern_match": None,
        }
    )
    assert signals["deploy_signal"].found is False

    # 2) Exclude staging, post-ticket, and stale (>6h) deployments; keep only prod/production in window.
    def filtered_deployments_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "sha": "staging_sha_excluded",
                    "created_at": "2025-05-10T14:20:00Z",
                    "description": "staging deploy",
                    "environment": "staging",
                },
                {
                    "sha": "post_ticket_sha_excluded",
                    "created_at": "2025-05-10T14:45:00Z",
                    "description": "deploy after ticket",
                    "environment": "production",
                },
                {
                    "sha": "stale_sha_excluded",
                    "created_at": "2025-05-10T07:00:00Z",
                    "description": "too old deploy",
                    "environment": "production",
                },
                {
                    "sha": "valid_prod_sha_123",
                    "created_at": "2025-05-10T14:18:00Z",
                    "description": "valid prod release",
                    "environment": "Prod",
                },
            ],
        )

    filtered_rows = fetch_signal_rows(
        cfg,
        ticket,
        transport=httpx.MockTransport(filtered_deployments_handler),
    )
    assert len(filtered_rows) == 1
    assert filtered_rows[0]["deploy_sha"] == "valid_prod_sha_123"
    assert filtered_rows[0]["deploy_description"] == "valid prod release"


def test_sentry_adapter_filters_by_ticket_time_window_and_customer_email():
    cfg = TenantConfig(
        tenant_id="ten_sentry_win",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-key",
        sentry_token="sntrys-window-token",
        sentry_org="window-org",
    )
    ticket = _make_ticket(
        "tkt-sentry-win",
        email="alice@acme.test",
        created_at=datetime.datetime(2025, 5, 10, 14, 38, 0),
    )

    # Window is [12:38:00Z, 14:53:00Z].
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "shortId": "TOO-OLD-1",
                    "title": "OldError",
                    "culprit": "old.py",
                    "level": "error",
                    "count": "5",
                    "firstSeen": "2025-05-10T11:00:00Z",
                    "lastSeen": "2025-05-10T12:30:00Z",
                    "userCount": 1,
                },
                {
                    "shortId": "TOO-LATE-2",
                    "title": "FutureError",
                    "culprit": "future.py",
                    "level": "error",
                    "count": "5",
                    "firstSeen": "2025-05-10T14:55:00Z",
                    "lastSeen": "2025-05-10T15:00:00Z",
                    "userCount": 1,
                },
                {
                    "shortId": "WRONG-USER-3",
                    "title": "OtherCustomerError",
                    "culprit": "other.py",
                    "level": "error",
                    "count": "5",
                    "firstSeen": "2025-05-10T14:20:00Z",
                    "lastSeen": "2025-05-10T14:35:00Z",
                    "userCount": 1,
                    "user": {"email": "bob@other.test"},
                },
                {
                    "shortId": "MATCH-4",
                    "title": "AliceCheckoutError",
                    "culprit": "checkout.py",
                    "level": "error",
                    "count": "12",
                    "firstSeen": "2025-05-10T14:25:00Z",
                    "lastSeen": "2025-05-10T14:40:00Z",
                    "userCount": 4,
                    "user": {"email": "alice@acme.test"},
                },
            ],
        )

    rows = fetch_signal_rows(cfg, ticket, transport=httpx.MockTransport(handler))
    assert len(rows) == 1
    assert rows[0]["sentry_issue_id"] == "MATCH-4"

    # When only out-of-window issues exist, sentry_signal.found must be False.
    def out_of_window_only(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "shortId": "STALE-9",
                    "title": "YesterdayError",
                    "culprit": "stale.py",
                    "level": "error",
                    "count": "100",
                    "firstSeen": "2025-05-09T10:00:00Z",
                    "lastSeen": "2025-05-09T11:00:00Z",
                    "userCount": 50,
                }
            ],
        )

    empty_rows = fetch_signal_rows(
        cfg,
        ticket,
        transport=httpx.MockTransport(out_of_window_only),
    )
    assert len(empty_rows) == 1
    assert empty_rows[0]["sentry_issue_id"] is None
    signals = signal_agent.run_signal_agent(
        {
            "ticket": ticket,
            "result_set": empty_rows,
            "tenant_config": cfg,
            "sentry_signal": None,
            "slack_signal": None,
            "deploy_signal": None,
            "linear_signal": None,
            "brief": None,
            "dispatched": False,
            "pattern_match": None,
        }
    )
    assert signals["sentry_signal"].found is False


@pytest.mark.asyncio
async def test_two_tenants_run_independently_with_decrypted_secrets_and_no_global_env(
    live_mt_env,
    monkeypatch,
):
    acme = _provision_tenant(
        "acme",
        "Acme Corp",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-acme-decrypted-111",
        intercom_token="ic-acme-token-111",
        sentry_token="sntrys-acme-token-111",
        sentry_org="acme-sentry",
        github_token="ghp_acmeGitHubToken111",
        github_repo="acme/payments",
    )
    globex = _provision_tenant(
        "globex",
        "Globex Inc",
        llm_provider="openrouter",
        llm_model="anthropic/claude-3.5-sonnet",
        llm_api_key="sk-or-globex-decrypted-222",
        intercom_token="ic-globex-token-222",
        sentry_token="sntrys-globex-token-222",
        sentry_org="globex-sentry",
        github_token="ghp_globexGitHubToken222",
        github_repo="globex/warehouse",
    )

    recorded_requests: list[tuple[str, str, dict[str, str], str]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        headers = {k.lower(): v for k, v in request.headers.items()}
        body_text = request.content.decode("utf-8", errors="replace")
        recorded_requests.append((request.method, url, headers, body_text))

        # Prove global sentinel values NEVER appear in any outbound request.
        for sentinel in (
            "GLOBAL-SENTINEL",
            "global-sentinel-org",
            "GLOBALSENTINELNEVERUSE",
        ):
            assert sentinel not in url
            assert sentinel not in json.dumps(headers)
            assert sentinel not in body_text

        # Intercom
        if url == "https://api.intercom.io/conversations/tkt-acme-1":
            assert headers["authorization"] == "Bearer ic-acme-token-111"
            return httpx.Response(200, json={"id": "tkt-acme-1"})
        if url == "https://api.intercom.io/conversations/tkt-globex-1":
            assert headers["authorization"] == "Bearer ic-globex-token-222"
            return httpx.Response(200, json={"id": "tkt-globex-1"})

        # Sentry
        if url.startswith("https://sentry.io/api/0/organizations/acme-sentry/issues/"):
            assert headers["authorization"] == "Bearer sntrys-acme-token-111"
            return httpx.Response(
                200,
                json=[
                    {
                        "shortId": "ACME-101",
                        "title": "StripeChargeError",
                        "culprit": "acme/payments.py:charge",
                        "level": "error",
                        "count": "320",
                        "firstSeen": "2025-05-10T14:21:00Z",
                        "lastSeen": "2025-05-10T14:35:00Z",
                        "userCount": 88,
                    }
                ],
            )
        if url.startswith("https://sentry.io/api/0/organizations/globex-sentry/issues/"):
            assert headers["authorization"] == "Bearer sntrys-globex-token-222"
            return httpx.Response(
                200,
                json=[
                    {
                        "shortId": "GLOBEX-202",
                        "title": "InventoryLockTimeout",
                        "culprit": "globex/warehouse.py:reserve",
                        "level": "error",
                        "count": "94",
                        "firstSeen": "2025-05-10T14:25:00Z",
                        "lastSeen": "2025-05-10T14:36:00Z",
                        "userCount": 24,
                    }
                ],
            )

        # GitHub
        if url.startswith("https://api.github.com/repos/acme/payments/deployments"):
            assert headers["authorization"] == "Bearer ghp_acmeGitHubToken111"
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "acme111sha",
                        "created_at": "2025-05-10T14:18:00Z",
                        "description": "acme payment retry refactor",
                        "environment": "production",
                    }
                ],
            )
        if url.startswith("https://api.github.com/repos/globex/warehouse/deployments"):
            assert headers["authorization"] == "Bearer ghp_globexGitHubToken222"
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "globex222sha",
                        "created_at": "2025-05-10T14:20:00Z",
                        "description": "globex warehouse lock tuning",
                        "environment": "production",
                    }
                ],
            )

        # Anthropic (Acme)
        if url == "https://api.anthropic.com/v1/messages":
            assert headers["x-api-key"] == "sk-ant-acme-decrypted-111"
            payload = json.loads(body_text)
            assert payload["model"] == "claude-sonnet-4-20250514"
            assert "ACME-101" in payload["messages"][0]["content"]
            assert "GLOBEX-202" not in payload["messages"][0]["content"]
            return _anthropic_http_response(
                _brief_payload(
                    service="acme-payments",
                    summary="Acme payment gateway regression from deploy acme111sha.",
                    confidence_pct=92,
                )
            )

        # OpenRouter (Globex)
        if url == "https://openrouter.ai/api/v1/chat/completions":
            assert headers["authorization"] == "Bearer sk-or-globex-decrypted-222"
            payload = json.loads(body_text)
            assert payload["model"] == "anthropic/claude-3.5-sonnet"
            assert payload["messages"][0]["role"] == "system"
            assert "GLOBEX-202" in payload["messages"][1]["content"]
            assert "ACME-101" not in payload["messages"][1]["content"]
            return _openai_http_response(
                _brief_payload(
                    service="globex-warehouse",
                    summary="Globex warehouse lock contention after deploy globex222sha.",
                    confidence_pct=84,
                    root_cause="service_degradation",
                ),
                model="anthropic/claude-3.5-sonnet",
            )

        raise AssertionError(f"Unhandled mock request: {request.method} {url}")

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(providers, "_http_transport", transport)
    monkeypatch.setattr(synthesis_agent, "_http_transport", transport)

    emitted_by_tenant: dict[str, list[dict]] = {acme.id: [], globex.id: []}

    async def fake_broadcast(event: dict, tenant_id: str | None = None):
        emitted_by_tenant[tenant_id].append(event)

    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    await webhook.run_pipeline(
        _make_ticket("tkt-acme-1", email="buyer@acme.test", body="Acme checkout fails"),
        tenant_id=acme.id,
    )
    await webhook.run_pipeline(
        _make_ticket("tkt-globex-1", email="ops@globex.test", body="Globex inventory stuck"),
        tenant_id=globex.id,
    )

    # Both tenants completed cleanly with tenant-scoped live source health (no Slack/Linear!).
    for tid, expected_service in ((acme.id, "acme-payments"), (globex.id, "globex-warehouse")):
        events = emitted_by_tenant[tid]
        assert [e["event"] for e in events] == [
            "started",
            "sources_checked",
            "coral_done",
            "signal_done",
            "synthesis_done",
            "completed",
        ]
        sources_event = events[1]
        assert sources_event["available_sources"] == ["intercom", "sentry", "github"]
        assert "slack" not in sources_event["available_sources"]
        assert "linear" not in sources_event["available_sources"]
        assert sources_event["healthy"] is True

        signal_event = events[3]
        assert signal_event["signals_found"] == ["sentry", "deploy"]

        completed_event = events[5]
        assert completed_event["brief"]["affected_service"] == expected_service

    # Verify tenant DB isolation: each tenant only sees its own saved brief.
    with tenant_context(acme.id):
        acme_briefs = db_ops.get_recent_briefs()
        assert len(acme_briefs) == 1
        assert acme_briefs[0]["ticket_id"] == "tkt-acme-1"
        assert acme_briefs[0]["affected_service"] == "acme-payments"
        assert db_ops.ticket_exists("tkt-globex-1") is False

    with tenant_context(globex.id):
        globex_briefs = db_ops.get_recent_briefs()
        assert len(globex_briefs) == 1
        assert globex_briefs[0]["ticket_id"] == "tkt-globex-1"
        assert globex_briefs[0]["affected_service"] == "globex-warehouse"
        assert db_ops.ticket_exists("tkt-acme-1") is False


def test_openai_compatible_provider_and_secret_rotation_take_effect_immediately(
    live_mt_env,
    monkeypatch,
):
    tenant = _provision_tenant(
        "initech",
        "Initech",
        llm_provider="openai_compatible",
        llm_model="llama-3.3-70b",
        llm_api_key="sk-compat-initial-key-v1",
        llm_base_url="https://llm.initech.example/v1",
    )

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )

    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://llm.initech.example/v1/chat/completions"
        seen_auth_headers.append(request.headers["authorization"])
        return _openai_http_response(
            _brief_payload(service="initech-api", summary="OpenAI-compatible brief"),
            model="llama-3.3-70b",
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(handler))

    # First load uses v1 key.
    cfg_v1 = load_tenant_config(tenant.id)
    assert cfg_v1.llm_api_key == "sk-compat-initial-key-v1"
    raw_v1 = synthesis_agent.invoke_llm(cfg_v1, "sys", "user prompt")
    assert "initech-api" in raw_v1

    # Rotate secret in control DB without restarting process -> next load uses v2 immediately.
    save_tenant_secret(tenant.id, "llm", "sk-compat-rotated-key-v2")
    cfg_v2 = load_tenant_config(tenant.id)
    assert cfg_v2.llm_api_key == "sk-compat-rotated-key-v2"
    raw_v2 = synthesis_agent.invoke_llm(cfg_v2, "sys", "user prompt")
    assert "initech-api" in raw_v2

    assert seen_auth_headers == [
        "Bearer sk-compat-initial-key-v1",
        "Bearer sk-compat-rotated-key-v2",
    ]


@pytest.mark.asyncio
async def test_provider_auth_failure_and_timeout_are_isolated_to_failing_tenant_and_redacted(
    live_mt_env,
    monkeypatch,
    caplog,
):
    failing_tenant = _provision_tenant(
        "badtenant",
        "Bad Auth Tenant",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-badtenant-secret-999",
        sentry_token="sntrys-badtenant-secret-999",
        sentry_org="bad-sentry",
        github_token="ghp_badtenantSecret999",
        github_repo="bad/repo",
    )
    healthy_tenant = _provision_tenant(
        "goodtenant",
        "Good Tenant",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-goodtenant-secret-777",
        sentry_token="sntrys-goodtenant-secret-777",
        sentry_org="good-sentry",
        github_token="ghp_goodtenantSecret777",
        github_repo="good/repo",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "bad-sentry" in url:
            # Simulate upstream 401 containing token echo to prove redaction.
            return httpx.Response(
                401,
                text="Invalid token sntrys-badtenant-secret-999",
            )
        if "good-sentry" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "shortId": "GOOD-1",
                        "title": "MinorError",
                        "culprit": "good/app.py:run",
                        "level": "error",
                        "count": "5",
                        "firstSeen": "2025-05-10T14:21:00Z",
                        "lastSeen": "2025-05-10T14:22:00Z",
                        "userCount": 2,
                    }
                ],
            )
        if "good/repo/deployments" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "goodsha123",
                        "created_at": "2025-05-10T14:15:00Z",
                        "description": "good release",
                        "environment": "production",
                    }
                ],
            )
        if url == "https://api.anthropic.com/v1/messages":
            return _anthropic_http_response(
                _brief_payload(service="good-service", summary="Healthy tenant succeeded")
            )
        raise AssertionError(f"Unexpected request: {url}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(providers, "_http_transport", transport)
    monkeypatch.setattr(synthesis_agent, "_http_transport", transport)

    emitted: dict[str, list[dict]] = {failing_tenant.id: [], healthy_tenant.id: []}

    async def fake_broadcast(event: dict, tenant_id: str | None = None):
        emitted[tenant_id].append(event)

    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    with caplog.at_level(logging.WARNING):
        await asyncio.gather(
            webhook.run_pipeline(
                _make_ticket("tkt-bad-1", email="u@bad.test"),
                tenant_id=failing_tenant.id,
            ),
            webhook.run_pipeline(
                _make_ticket("tkt-good-1", email="u@good.test"),
                tenant_id=healthy_tenant.id,
            ),
        )

    # Failing tenant received a redacted error event.
    bad_events = emitted[failing_tenant.id]
    assert [e["event"] for e in bad_events] == ["started", "sources_checked", "error"]
    err_msg = bad_events[2]["message"]
    assert failing_tenant.id in err_msg
    assert "401" in err_msg
    assert "sntrys-badtenant-secret-999" not in err_msg
    assert "sk-ant-badtenant-secret-999" not in err_msg
    assert "sntrys-badtenant-secret-999" not in caplog.text

    # Healthy tenant was completely unaffected and completed with its brief.
    good_events = emitted[healthy_tenant.id]
    assert [e["event"] for e in good_events] == [
        "started",
        "sources_checked",
        "coral_done",
        "signal_done",
        "synthesis_done",
        "completed",
    ]
    assert good_events[-1]["brief"]["affected_service"] == "good-service"


def test_http_retries_503_with_jitter_and_fails_immediately_on_401_403_404(monkeypatch):
    sleep_delays: list[float] = []
    monkeypatch.setattr(providers, "_sleep", lambda d: sleep_delays.append(d))

    cfg = TenantConfig(
        tenant_id="ten_retry",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-retry-secret",
        sentry_token="sntrys-retry-secret-abc",
        sentry_org="retry-org",
    )
    ticket = _make_ticket("tkt-retry")

    # 1) Transient 503 twice, then 200 on 3rd attempt -> succeeds with 2 jittered sleeps.
    attempts = {"count": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(
            200,
            json=[
                {
                    "shortId": "RETRY-1",
                    "title": "RecoveredError",
                    "culprit": "app.py:main",
                    "level": "error",
                    "count": "10",
                    "firstSeen": "2025-05-10T14:20:00Z",
                    "lastSeen": "2025-05-10T14:21:00Z",
                    "userCount": 3,
                }
            ],
        )

    rows = fetch_signal_rows(
        cfg,
        ticket,
        transport=httpx.MockTransport(flaky_handler),
        retry_base_delay=0.1,
    )
    assert attempts["count"] == 3
    assert len(sleep_delays) == 2
    assert all(delay >= 0.1 for delay in sleep_delays)
    assert rows[0]["sentry_issue_id"] == "RETRY-1"

    # 2) 401, 403, 404 MUST fail immediately on attempt 1 without retrying.
    for status in (401, 403, 404):
        sleep_delays.clear()
        calls = {"count": 0}

        def non_retry_handler(request: httpx.Request, code=status) -> httpx.Response:
            calls["count"] += 1
            return httpx.Response(code, text=f"error for sntrys-retry-secret-abc ({code})")

        with pytest.raises(TenantProviderError) as exc_info:
            fetch_signal_rows(
                cfg,
                ticket,
                transport=httpx.MockTransport(non_retry_handler),
                retry_base_delay=0.1,
            )

        assert calls["count"] == 1
        assert sleep_delays == []
        assert exc_info.value.tenant_id == "ten_retry"
        assert exc_info.value.provider == "sentry"
        assert exc_info.value.status_code == status
        assert "sntrys-retry-secret-abc" not in str(exc_info.value)


def test_http_rejects_timeouts_redirects_and_oversized_responses(monkeypatch):
    monkeypatch.setattr(providers, "_sleep", lambda d: None)

    cfg = TenantConfig(
        tenant_id="ten_limits",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-limits-key",
        sentry_token="sntrys-limits-secret",
        sentry_org="limits-org",
    )
    ticket = _make_ticket("tkt-limits")

    # Timeout retries max_retries + 1 times then raises redacted TenantProviderError.
    timeout_calls = {"count": 0}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        timeout_calls["count"] += 1
        raise httpx.ReadTimeout("Timed out with sntrys-limits-secret")

    with pytest.raises(TenantProviderError) as timeout_exc:
        fetch_signal_rows(
            cfg,
            ticket,
            transport=httpx.MockTransport(timeout_handler),
            max_retries=2,
            retry_base_delay=0.01,
        )
    assert timeout_calls["count"] == 3
    assert "sntrys-limits-secret" not in str(timeout_exc.value)
    assert timeout_exc.value.tenant_id == "ten_limits"

    # Redirect (302) is rejected immediately without following.
    redirect_calls = {"count": 0}

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        redirect_calls["count"] += 1
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    with pytest.raises(TenantProviderError) as redir_exc:
        fetch_signal_rows(
            cfg,
            ticket,
            transport=httpx.MockTransport(redirect_handler),
        )
    assert redirect_calls["count"] == 1
    assert redir_exc.value.status_code == 302

    # Oversized body (> max_response_bytes) is rejected without retry.
    oversized_calls = {"count": 0}

    def oversized_handler(request: httpx.Request) -> httpx.Response:
        oversized_calls["count"] += 1
        return httpx.Response(200, content=b"[" + (b"x" * 2048) + b"]")

    with pytest.raises(TenantProviderError) as size_exc:
        fetch_signal_rows(
            cfg,
            ticket,
            transport=httpx.MockTransport(oversized_handler),
            max_response_bytes=512,
        )
    assert oversized_calls["count"] == 1
    assert "maximum size limit" in str(size_exc.value)


def test_llm_factory_retries_503_fails_fast_on_401_and_never_uses_fallback_in_live_mode(
    live_mt_env,
    monkeypatch,
):
    cfg = TenantConfig(
        tenant_id="ten_llm_err",
        llm_provider="openrouter",
        llm_model="openai/gpt-4o-mini",
        llm_api_key="sk-or-secret-llm-token-555",
    )

    # 1) Transient 503 succeeds on retry.
    attempts = {"count": 0}

    def flaky_llm(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, json={"error": {"message": "upstream overloaded"}})
        return _openai_http_response(
            _brief_payload(service="retry-svc", summary="Recovered after 503"),
            model="openai/gpt-4o-mini",
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(flaky_llm))
    text = synthesis_agent.invoke_llm(cfg, "sys", "user", retry_base_delay=0.0)
    assert attempts["count"] == 2
    assert "retry-svc" in text

    # 2) 401 fails immediately without retrying and redacts key.
    auth_calls = {"count": 0}

    def auth_fail_llm(request: httpx.Request) -> httpx.Response:
        auth_calls["count"] += 1
        return httpx.Response(
            401,
            json={"error": {"message": "Invalid key sk-or-secret-llm-token-555"}},
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(auth_fail_llm))
    with pytest.raises(TenantProviderError) as auth_exc:
        synthesis_agent.invoke_llm(cfg, "sys", "user", retry_base_delay=0.0)
    assert auth_calls["count"] == 1
    assert auth_exc.value.status_code == 401
    assert auth_exc.value.tenant_id == "ten_llm_err"
    assert "sk-or-secret-llm-token-555" not in str(auth_exc.value)

    # 3) Live synthesis NEVER falls back to mock_data/brief_fallback_*.json on bad JSON.
    bad_json_calls = {"count": 0}

    def invalid_json_llm(request: httpx.Request) -> httpx.Response:
        bad_json_calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl_bad",
                "object": "chat.completion",
                "created": 1746887880,
                "model": "openai/gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "not valid json"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(invalid_json_llm))
    with pytest.raises(RuntimeError, match="synthesis failed after retries"):
        synthesis_agent.run_synthesis_agent(
            {
                "ticket": _make_ticket("tkt-no-fallback"),
                "result_set": [],
                "sentry_signal": None,
                "slack_signal": None,
                "deploy_signal": None,
                "linear_signal": None,
                "brief": None,
                "dispatched": False,
                "pattern_match": None,
                "tenant_config": cfg,
            }
        )
    assert bad_json_calls["count"] == 2


def test_coral_adapter_switch_and_live_health_checks(live_mt_env, monkeypatch):
    # Optional signal_adapter='coral' hook remains wired behind fetch_signal_rows.
    called = {}

    def fake_coral_query(sql: str, params: dict | None = None):
        called["params"] = params
        return [
            {
                "sentry_issue_id": "CORAL-7",
                "error_title": "CoralError",
                "error_culprit": "svc.py:fn",
                "error_level": "error",
                "error_occurrences": 3,
                "error_first_seen": "2025-05-10T14:21:00",
                "error_last_seen": "2025-05-10T14:22:00",
                "affected_users": 2,
            }
        ]

    import coral.client as coral_client_module

    monkeypatch.setattr(coral_client_module, "coral_query", fake_coral_query)

    coral_cfg = TenantConfig(
        tenant_id="ten_coral",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-coral-key",
        signal_adapter="coral",
        coral_workspace="owner-demo",
    )
    rows = fetch_signal_rows(coral_cfg, _make_ticket("tkt-coral-opt"))
    assert called["params"] == {"ticket_id": "tkt-coral-opt"}
    assert len(rows) == 1
    assert set(rows[0].keys()) == set(SIGNAL_COLUMNS)
    assert rows[0]["sentry_issue_id"] == "CORAL-7"

    # Live source health check never claims Slack or Linear.
    direct_cfg = TenantConfig(
        tenant_id="ten_health",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-health-key",
        intercom_token="ic-tok",
        sentry_token="sn-tok",
        sentry_org="health-org",
        github_token="gh-tok",
        github_repo="health/repo",
    )
    live_health = webhook.check_coral_sources_health(tenant_config=direct_cfg)
    assert live_health == {
        "available_sources": ["intercom", "sentry", "github"],
        "count": 3,
        "healthy": True,
    }
    assert "slack" not in live_health["available_sources"]
    assert "linear" not in live_health["available_sources"]

    # Missing tenant config in live mode fails closed without using global settings.
    with pytest.raises(TenantConfigurationError):
        coral_agent.run_coral_agent(
            {
                "ticket": _make_ticket("tkt-no-tenant"),
                "result_set": [],
                "sentry_signal": None,
                "slack_signal": None,
                "deploy_signal": None,
                "linear_signal": None,
                "brief": None,
                "dispatched": False,
                "pattern_match": None,
                "tenant_config": None,
            }
        )


def test_anthropic_explicit_base_url_ignores_process_env_override(
    live_mt_env,
    monkeypatch,
):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil-redirect.example.com")

    cfg = TenantConfig(
        tenant_id="ten_ant_url",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-pinned-base-url-key",
    )

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return _anthropic_http_response(
            _brief_payload(service="ant-svc", summary="Anthropic base_url pinned")
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(handler))
    raw = synthesis_agent.invoke_llm(cfg, "sys", "user", retry_base_delay=0.0)
    assert "ant-svc" in raw
    assert seen_urls == ["https://api.anthropic.com/v1/messages"]


def test_non_object_json_from_llm_triggers_validation_retry(
    live_mt_env,
    monkeypatch,
):
    tenant = _provision_tenant(
        "nonobj",
        "Non Object JSON Tenant",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-nonobj-key",
    )
    cfg = load_tenant_config(tenant.id)

    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_array",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-20250514",
                    "content": [{"type": "text", "text": '["not", "an", "object"]'}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 10},
                },
            )
        return _anthropic_http_response(
            _brief_payload(service="recovered-svc", summary="Recovered after non-object JSON")
        )

    monkeypatch.setattr(synthesis_agent, "_http_transport", httpx.MockTransport(handler))
    with tenant_context(tenant.id):
        result = synthesis_agent.run_synthesis_agent(
            {
                "ticket": _make_ticket("tkt-nonobj"),
                "result_set": [],
                "sentry_signal": None,
                "slack_signal": None,
                "deploy_signal": None,
                "linear_signal": None,
                "brief": None,
                "dispatched": False,
                "pattern_match": None,
                "tenant_config": cfg,
            }
        )

    assert calls["count"] == 2
    assert result["brief"].affected_service == "recovered-svc"


def test_llm_transport_rejects_oversized_response_and_ssrf_private_dns(
    live_mt_env,
    monkeypatch,
):
    # 1) Oversized streamed response rejected with TenantLLMError before SDK parsing, no retries.
    ant_cfg = TenantConfig(
        tenant_id="ten_oversized_llm",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key="sk-ant-oversized-key",
    )
    calls = {"count": 0}

    def oversized_llm_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, content=b"{" + (b"a" * 4096) + b"}")

    monkeypatch.setattr(
        synthesis_agent,
        "_http_transport",
        httpx.MockTransport(oversized_llm_handler),
    )
    with pytest.raises(TenantLLMError, match="maximum size limit") as size_exc:
        synthesis_agent.invoke_llm(
            ant_cfg,
            "sys",
            "user",
            max_response_bytes=512,
            retry_base_delay=0.0,
        )
    assert calls["count"] == 1
    assert size_exc.value.tenant_id == "ten_oversized_llm"

    # 2) Content-Length exceeding ceiling is also rejected immediately.
    cl_calls = {"count": 0}

    def oversized_header_handler(request: httpx.Request) -> httpx.Response:
        cl_calls["count"] += 1
        return httpx.Response(
            200,
            headers={"Content-Length": "9999999"},
            content=b"{}",
        )

    monkeypatch.setattr(
        synthesis_agent,
        "_http_transport",
        httpx.MockTransport(oversized_header_handler),
    )
    with pytest.raises(TenantLLMError, match="maximum size limit"):
        synthesis_agent.invoke_llm(
            ant_cfg,
            "sys",
            "user",
            max_response_bytes=1024,
            retry_base_delay=0.0,
        )
    assert cl_calls["count"] == 1

    # 3) DNS resolution to private/link-local/loopback IP is rejected before transport sends request.
    compat_cfg = TenantConfig(
        tenant_id="ten_ssrf_dns",
        llm_provider="openai_compatible",
        llm_model="gpt-4o-mini",
        llm_api_key="sk-compat-ssrf-key",
        llm_base_url="https://rebind.attacker.example/v1",
    )

    transport_calls = {"count": 0}

    def should_not_be_called(request: httpx.Request) -> httpx.Response:
        transport_calls["count"] += 1
        raise AssertionError("Transport must not be called when DNS resolves to disallowed IP")

    monkeypatch.setattr(
        synthesis_agent,
        "_http_transport",
        httpx.MockTransport(should_not_be_called),
    )

    for bad_ip in ("169.254.169.254", "10.0.0.5", "127.0.0.1", "::ffff:127.0.0.1"):
        family = socket.AF_INET6 if ":" in bad_ip else socket.AF_INET
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *args, ip=bad_ip, fam=family, **kwargs: [
                (fam, socket.SOCK_STREAM, 6, "", (ip, port))
            ],
        )
        with pytest.raises(TenantLLMError, match="disallowed private or internal IP") as ssrf_exc:
            synthesis_agent.invoke_llm(compat_cfg, "sys", "user", retry_base_delay=0.0)
        assert ssrf_exc.value.tenant_id == "ten_ssrf_dns"

    assert transport_calls["count"] == 0


@pytest.mark.asyncio
async def test_run_pipeline_redacts_opaque_secrets_in_chained_exception_tracebacks(
    live_mt_env,
    monkeypatch,
    caplog,
):
    opaque_secret = "opaque_tenant_credential_994411_xyz"
    tenant = _provision_tenant(
        "chained",
        "Chained Error Tenant",
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-20250514",
        llm_api_key=opaque_secret,
    )

    async def failing_ainvoke(payload):
        try:
            raise ValueError(f"upstream rejected opaque credential {opaque_secret}")
        except ValueError as inner:
            raise RuntimeError("outer pipeline failure") from inner

    emitted: list[dict] = []

    async def fake_broadcast(event: dict, tenant_id: str | None = None):
        emitted.append(event)

    monkeypatch.setattr(webhook, "nexus_graph", type("G", (), {"ainvoke": staticmethod(failing_ainvoke)})())
    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    with caplog.at_level(logging.ERROR):
        await webhook.run_pipeline(
            _make_ticket("tkt-chained-err"),
            tenant_id=tenant.id,
        )

    assert emitted[-1]["event"] == "error"
    assert opaque_secret not in emitted[-1]["message"]
    assert opaque_secret not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_demo_mode_full_graph_still_runs_with_mock_fixtures(monkeypatch):
    """Ensure DEMO_MODE=True continues working end-to-end without tenant secrets."""
    monkeypatch.setattr(settings, "DEMO_MODE", True)

    demo_health = webhook.check_coral_sources_health()
    assert demo_health["available_sources"] == ["sentry", "slack", "github", "linear"]
    assert demo_health["count"] == 4
    assert demo_health["healthy"] is True

    result = nexus_graph.invoke({"ticket": _make_ticket("ticket_checkout")})
    assert result["brief"] is not None
    assert result["brief"].root_cause == "known_bug"
    assert result["sentry_signal"].found is True
    assert result["slack_signal"].found is True
    assert result["deploy_signal"].found is True
    assert result["linear_signal"].found is True
    assert result["dispatched"] is False
