import json
import pytest

from api import stream as stream_api
from api import webhook as webhook_api
from config import settings
from main import create_app
from scripts import load_test


def test_sign_intercom_payload_matches_backend_verify_hmac(monkeypatch):
    secret = "pilot_hmac_secret_123"
    monkeypatch.setattr(settings, "INTERCOM_WEBHOOK_SECRET", secret)

    body = load_test.build_intercom_webhook_payload("ticket_sig_1", 1)
    signature = load_test.sign_intercom_payload(body, secret)

    assert signature.startswith("sha256=")
    assert webhook_api.verify_hmac(body, signature) is True
    assert webhook_api.verify_hmac(body, "sha256=invalid") is False

    parsed = json.loads(body.decode("utf-8"))
    assert parsed["data"]["item"]["id"] == "ticket_sig_1"
    assert parsed["data"]["item"]["user"]["email"] == "loadtest-1@example.org"


def test_latency_percentiles_and_summary():
    values = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]

    assert load_test.compute_percentile([], 95) == 0.0
    assert load_test.compute_percentile([42.5], 95) == 42.5
    assert load_test.compute_percentile(values, 50) == 55.0
    assert load_test.compute_percentile(values, 95) == 95.5
    assert load_test.compute_percentile(values, 99) == 99.1

    summary = load_test.summarize_latencies(values)
    assert summary == {
        "min_ms": 10.0,
        "mean_ms": 55.0,
        "p50_ms": 55.0,
        "p95_ms": 95.5,
        "p99_ms": 99.1,
        "max_ms": 100.0,
    }


def test_evaluate_thresholds_detects_failures():
    passing_report = {
        "sse": {"requested_clients": 3, "connections_succeeded": 3},
        "webhooks": {"sent_requests": 2, "latency": {"p95_ms": 45.0}},
        "summary": {"overall_error_rate": 0.0},
    }
    passed, failures = load_test.evaluate_thresholds(
        passing_report,
        max_p95_ms=250.0,
        max_error_rate=0.01,
    )
    assert passed is True
    assert failures == []

    failing_report = {
        "sse": {"requested_clients": 3, "connections_succeeded": 0},
        "webhooks": {"sent_requests": 2, "latency": {"p95_ms": 620.0}},
        "summary": {"overall_error_rate": 0.5},
    }
    passed, failures = load_test.evaluate_thresholds(
        failing_report,
        max_p95_ms=250.0,
        max_error_rate=0.01,
    )
    assert passed is False
    assert len(failures) == 3


@pytest.mark.asyncio
async def test_in_process_mini_load_run_with_sse_and_signed_webhooks(
    monkeypatch, mock_brief
):
    secret = "inprocess_load_secret"
    monkeypatch.setattr(settings, "INTERCOM_WEBHOOK_SECRET", secret)

    class FakeGraph:
        async def ainvoke(self, payload):
            return {
                "result_set": [{"source": "sentry"}],
                "brief": mock_brief,
            }

    monkeypatch.setattr(webhook_api, "nexus_graph", FakeGraph())
    app = create_app()

    report = await load_test.run_load_test(
        in_process=True,
        app=app,
        sse_clients=3,
        webhooks_per_minute=120.0,
        duration_seconds=1.0,
        webhook_secret=secret,
        max_p95_ms=2000.0,
        max_error_rate=0.0,
        drain_seconds=0.3,
    )

    assert report["passed"] is True, report["failures"]
    assert report["mode"] == "in_process"
    assert report["summary"]["overall_error_rate"] == 0.0
    assert report["summary"]["total_errors"] == 0

    assert report["sse"]["requested_clients"] == 3
    assert report["sse"]["connections_succeeded"] == 3
    assert report["sse"]["connection_errors"] == 0
    assert report["sse"]["comments_received"] >= 3
    # 2 webhooks * multiple pipeline SSE events * 3 subscribers
    assert report["sse"]["events_received"] >= 6

    assert report["webhooks"]["sent_requests"] == 2
    assert report["webhooks"]["succeeded"] == 2
    assert report["webhooks"]["failed"] == 0
    assert report["webhooks"]["status_counts"] == {"200": 2}
    assert report["webhooks"]["latency"]["p95_ms"] >= 0.0

    # Ensure all SSE subscribers cleaned up cleanly after disconnect.
    assert not stream_api.subscribers_by_tenant


def test_cli_main_in_process_exits_zero(monkeypatch, capsys, mock_brief):
    secret = "cli_load_secret"
    monkeypatch.setattr(settings, "INTERCOM_WEBHOOK_SECRET", secret)

    class FakeGraph:
        async def ainvoke(self, payload):
            return {
                "result_set": [],
                "brief": mock_brief,
            }

    monkeypatch.setattr(webhook_api, "nexus_graph", FakeGraph())

    exit_code = load_test.main(
        [
            "--in-process",
            "--sse-clients",
            "2",
            "--webhooks-per-minute",
            "120",
            "--duration-seconds",
            "1",
            "--webhook-secret",
            secret,
            "--max-p95-ms",
            "2000",
            "--max-error-rate",
            "0",
        ]
    )

    assert exit_code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["passed"] is True
    assert output["webhooks"]["succeeded"] == 2
    assert output["sse"]["connections_succeeded"] == 2
