import json
import hashlib
import hmac
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import webhook
from jobs.queue import get_job, list_jobs, ticket_from_job_payload


@pytest.fixture(autouse=True)
def clear_active_ticket_runs():
    webhook.active_ticket_runs.clear()
    yield
    webhook.active_ticket_runs.clear()


def make_signature(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_webhook_rejects_bad_signature(client):
    body = json.dumps({"data": {"item": {"id": "x"}}})
    response = client.post(
        "/webhook/intercom",
        data=body,
        headers={"X-Hub-Signature-256": "sha256=bad"},
    )

    assert response.status_code == 401


def test_webhook_accepts_demo_bypass_and_schedules_task(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    body = (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_checkout.json").read_text()
    response = client.post(
        "/webhook/intercom",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued"
    assert data["ticket_id"] == "ticket_checkout"
    job = get_job(data["job_id"])
    assert job is not None
    assert job.status == "queued"
    assert job.ticket_id == "ticket_checkout"
    assert ticket_from_job_payload(job.payload).ticket_id == "ticket_checkout"


def test_webhook_accepts_null_tags_as_empty_list(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    payload = json.loads(
        (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_checkout.json").read_text()
    )
    payload["data"]["item"]["tags"] = None

    response = client.post(
        "/webhook/intercom",
        content=json.dumps(payload),
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 200
    job = get_job(response.json()["job_id"])
    assert job is not None
    assert ticket_from_job_payload(job.payload).tags == []


def test_webhook_accepts_valid_hmac(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    body = (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_login.json").read_text().encode()
    signature = make_signature(body, webhook.settings.INTERCOM_WEBHOOK_SECRET)

    response = client.post(
        "/webhook/intercom",
        content=body,
        headers={"X-Hub-Signature-256": signature},
    )

    assert response.status_code == 200
    job = get_job(response.json()["job_id"])
    assert job is not None
    assert job.ticket_id == "ticket_login"


def test_webhook_rejects_invalid_json(client):
    response = client.post(
        "/webhook/intercom",
        data="{not-json",
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid JSON payload"


def test_webhook_rejects_missing_required_field(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    payload = json.loads(
        (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_checkout.json").read_text()
    )
    del payload["data"]["item"]["user"]

    response = client.post(
        "/webhook/intercom",
        data=json.dumps(payload),
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 400
    assert "Missing required field" in response.json()["detail"]


def test_webhook_skips_already_processed_ticket(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: True)

    body = (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_payment.json").read_text()
    response = client.post(
        "/webhook/intercom",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "already_processed"
    assert list_jobs() == []


def test_webhook_skips_active_duplicate_ticket(client, monkeypatch):
    monkeypatch.setattr(webhook.db_ops, "ticket_exists", lambda ticket_id: False)

    body = (Path(__file__).resolve().parents[1] / "mock_data" / "ticket_checkout.json").read_text()
    first = client.post(
        "/webhook/intercom",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "queued"

    second = client.post(
        "/webhook/intercom",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=demo_bypass"},
    )

    assert second.status_code == 200
    assert second.json()["status"] == "duplicate_ignored"
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(list_jobs()) == 1


@pytest.mark.asyncio
async def test_run_pipeline_emits_canonical_lifecycle_events(monkeypatch, mock_ticket, mock_brief):
    events = []

    async def fake_ainvoke(payload):
        return {
            "result_set": [{"id": "row1"}, {"id": "row2"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=True),
            "linear_signal": SimpleNamespace(found=False),
            "brief": mock_brief,
        }

    async def fake_broadcast(event):
        events.append(event)

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))
    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    webhook.active_ticket_runs.add(mock_ticket.ticket_id)
    await webhook.run_pipeline(mock_ticket)

    assert [event["event"] for event in events] == [
        "started",
        "sources_checked",
        "coral_done",
        "signal_done",
        "synthesis_done",
        "completed",
    ]
    assert events[2]["row_count"] == 2
    assert events[3]["signals_found"] == ["sentry", "deploy"]
    assert events[4]["confidence_pct"] == mock_brief.confidence_pct
    assert events[4]["root_cause"] == mock_brief.root_cause
    assert mock_ticket.ticket_id not in webhook.active_ticket_runs


@pytest.mark.asyncio
async def test_run_pipeline_handles_scenario_b_all_null_signals(
    monkeypatch,
    mock_ticket,
    mock_brief,
):
    events = []
    scenario_b_rows = json.loads(
        (Path(__file__).resolve().parents[1] / "mock_data" / "coral_result_b.json").read_text()
    )

    async def fake_ainvoke(payload):
        return {
            "result_set": scenario_b_rows,
            "sentry_signal": SimpleNamespace(found=False),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": mock_brief,
        }

    async def fake_broadcast(event):
        events.append(event)

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))
    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    webhook.active_ticket_runs.add(mock_ticket.ticket_id)
    await webhook.run_pipeline(mock_ticket)

    assert [event["event"] for event in events] == [
        "started",
        "sources_checked",
        "coral_done",
        "signal_done",
        "synthesis_done",
        "completed",
    ]
    assert events[2]["row_count"] == 1
    assert events[3]["signals_found"] == []
    assert mock_ticket.ticket_id not in webhook.active_ticket_runs


@pytest.mark.asyncio
async def test_run_pipeline_emits_error_and_cleans_active_ticket(monkeypatch, mock_ticket):
    events = []

    async def fake_ainvoke(payload):
        raise RuntimeError("graph failed")

    async def fake_broadcast(event):
        events.append(event)

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))
    monkeypatch.setattr(webhook, "broadcast", fake_broadcast)

    webhook.active_ticket_runs.add(mock_ticket.ticket_id)
    await webhook.run_pipeline(mock_ticket)

    assert [event["event"] for event in events] == ["started", "sources_checked", "error"]
    assert events[2]["message"] == "graph failed"
    assert mock_ticket.ticket_id not in webhook.active_ticket_runs
