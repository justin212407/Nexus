"""Comprehensive tests for Issue #42: durable SQLite jobs, retries, concurrency cap,
restart lease recovery, non-blocking Coral subprocess, and per-tenant webhook ingress."""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import stream, webhook
from config import settings
from coral import client as coral_client
from db import ops as db_ops
from db.control import get_control_session
from db.session import init_db
from jobs import worker as worker_module
from jobs.queue import (
    claim_next_job,
    complete_job,
    enqueue_job,
    extend_lease,
    fail_job,
    get_job,
    get_job_by_ticket,
    list_jobs,
    recover_expired_leases,
    release_cancelled_job,
    ticket_to_job_payload,
)
from jobs.worker import JobWorker
from main import create_app
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from tenants.context import clear_tenant_context, tenant_context
from tenants.secrets import save_tenant_secret
from tenants.service import create_tenant, delete_tenant, update_tenant_status


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _intercom_payload(
    ticket_id: str,
    *,
    email: str = "customer@acme.test",
    body: str = "Checkout returns HTTP 500",
    priority: str = "urgent",
    tags: list[str] | None = None,
) -> bytes:
    payload = {
        "data": {
            "item": {
                "id": ticket_id,
                "user": {"email": email},
                "conversation_message": {"body": body},
                "created_at": "2026-05-10T14:38:00+00:00",
                "priority": priority,
                "tags": {"tags": [{"name": name} for name in (tags or ["billing"])]},
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _make_brief(
    *,
    service: str = "CheckoutService",
    summary: str = "NullPointerException after deploy",
    confidence: int = 92,
) -> TechnicalBrief:
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=confidence,
        severity="high",
        affected_service=service,
        affected_users=48,
        summary=summary,
        signals_used=["sentry", "deploy"],
        causal_chain=["14:20 - deploy pushed", "14:25 - spike in errors"],
        engineer_summary=summary,
        draft_customer_response="We have identified the root cause and are rolling back.",
        recommended_action="Rollback latest deploy.",
        linear_issue_id=None,
    )


@pytest.fixture
def durable_mt_env(monkeypatch, tmp_path):
    """Isolated multi-tenant environment with encrypted master key for durable job tests."""
    clear_tenant_context()
    stream.subscribers_by_tenant.clear()

    master_key_path = tmp_path / "master.key"
    master_key_path.write_text(
        f"{base64.b64encode(os.urandom(32)).decode('ascii')}\n",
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
    monkeypatch.setattr(settings, "BASE_DOMAIN", "example.com")
    monkeypatch.setattr(
        settings,
        "ALLOWED_HOSTS",
        "example.com,*.example.com,testserver,localhost,127.0.0.1",
    )
    monkeypatch.setattr(settings, "PRODUCTION_MODE", False)
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "LOCAL_DEV_BYPASS", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "READY_MIN_FREE_BYTES", 1)
    monkeypatch.setattr(settings, "INTERCOM_WEBHOOK_SECRET", "global-sentinel-secret")
    monkeypatch.setattr(settings, "JOB_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "JOB_LEASE_SECONDS", 60)
    monkeypatch.setattr(settings, "JOB_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "JOB_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(settings, "JOB_BACKOFF_BASE_SECONDS", 5.0)
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", True)

    init_db()
    yield tmp_path

    stream.subscribers_by_tenant.clear()
    clear_tenant_context()


@pytest.mark.asyncio
async def test_per_tenant_signed_webhook_creates_one_job_and_one_brief_only_in_target_tenant(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("alpha", "Alpha Inc")
    tenant_b, _ = create_tenant("beta", "Beta Inc")
    save_tenant_secret(tenant_a.id, "intercom_webhook", "whsec_alpha_unique_secret")
    save_tenant_secret(tenant_b.id, "intercom_webhook", "whsec_beta_unique_secret")

    brief_a = _make_brief(service="AlphaPayments", summary="Alpha checkout crash")

    async def fake_ainvoke(payload):
        ticket = payload["ticket"]
        db_ops.save_brief(ticket, brief_a)
        return {
            "result_set": [{"sentry_issue_id": "ALPHA-1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=True),
            "linear_signal": SimpleNamespace(found=False),
            "brief": brief_a,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))

    app = create_app()
    alpha_client = TestClient(app, base_url="https://alpha.example.com")
    raw_body = _intercom_payload("tkt-alpha-1", email="buyer@alpha.test")

    # Tenant B's signature against Tenant A's host MUST fail with 401 before enqueueing.
    wrong_tenant_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_beta_unique_secret")},
    )
    assert wrong_tenant_resp.status_code == 401
    assert list_jobs() == []

    # Global fallback secret MUST also fail closed with 401 in multi-tenant mode.
    global_secret_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, settings.INTERCOM_WEBHOOK_SECRET)},
    )
    assert global_secret_resp.status_code == 401
    assert list_jobs() == []

    # Invalid signature fails closed with 401 before enqueueing.
    bad_sig_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert bad_sig_resp.status_code == 401
    assert list_jobs() == []

    # Valid Tenant A signature creates exactly 1 durable job.
    ok_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_alpha_unique_secret")},
    )
    assert ok_resp.status_code == 200
    body_json = ok_resp.json()
    assert body_json["status"] == "queued"
    assert body_json["ticket_id"] == "tkt-alpha-1"
    job_id = body_json["job_id"]

    jobs = list_jobs()
    assert len(jobs) == 1
    assert jobs[0].id == job_id
    assert jobs[0].tenant_id == tenant_a.id
    assert jobs[0].status == "queued"

    # Duplicate Intercom retry while queued returns 200 duplicate_ignored without second job.
    dup_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_alpha_unique_secret")},
    )
    assert dup_resp.status_code == 200
    assert dup_resp.json()["status"] == "duplicate_ignored"
    assert dup_resp.json()["job_id"] == job_id
    assert len(list_jobs()) == 1

    # Process the durable job deterministically through JobWorker.
    worker = JobWorker(worker_id="test-worker-a")
    processed = await worker.process_one_job()
    assert processed is not None
    assert processed.id == job_id
    assert processed.status == "completed"
    assert processed.attempts == 1
    assert processed.completed_at is not None

    # Exactly 1 brief in Tenant A's DB and 0 in Tenant B's DB.
    with tenant_context(tenant_a.id):
        briefs_a = db_ops.get_recent_briefs()
        assert len(briefs_a) == 1
        assert briefs_a[0]["ticket_id"] == "tkt-alpha-1"
        assert briefs_a[0]["affected_service"] == "AlphaPayments"

    with tenant_context(tenant_b.id):
        assert db_ops.get_recent_briefs() == []

    # Post-completion retry returns 200 already_processed without creating a second job or brief.
    after_resp = alpha_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_alpha_unique_secret")},
    )
    assert after_resp.status_code == 200
    assert after_resp.json()["status"] == "already_processed"
    assert len(list_jobs()) == 1
    with tenant_context(tenant_a.id):
        assert len(db_ops.get_recent_briefs()) == 1


def test_webhook_fails_closed_when_tenant_secret_missing_rotated_or_host_unusable(
    durable_mt_env,
):
    tenant_no_secret, _ = create_tenant("nosecret", "No Secret Co")
    tenant_rot, _ = create_tenant("rotco", "Rotate Co")
    tenant_susp, _ = create_tenant("suspco", "Suspended Co")
    tenant_del, _ = create_tenant("delco", "Deleted Co")

    save_tenant_secret(tenant_rot.id, "intercom_webhook", "whsec_old_secret")
    save_tenant_secret(tenant_susp.id, "intercom_webhook", "whsec_susp_secret")
    save_tenant_secret(tenant_del.id, "intercom_webhook", "whsec_del_secret")
    update_tenant_status(tenant_susp.id, "suspended")
    delete_tenant(tenant_del.id, archive=False)

    app = create_app()
    raw_body = _intercom_payload("tkt-check-1")

    # Tenant with no configured intercom_webhook secret fails closed (401), never falls back.
    no_secret_client = TestClient(app, base_url="https://nosecret.example.com")
    assert (
        no_secret_client.post(
            "/webhook/intercom",
            content=raw_body,
            headers={
                "X-Hub-Signature-256": _sign(raw_body, settings.INTERCOM_WEBHOOK_SECRET)
            },
        ).status_code
        == 401
    )

    # Apex, unknown, suspended, and deleted hosts are rejected with 404 before enqueueing.
    for url, secret in (
        ("https://example.com", "whsec_old_secret"),
        ("https://unknown.example.com", "whsec_old_secret"),
        ("https://suspco.example.com", "whsec_susp_secret"),
        ("https://delco.example.com", "whsec_del_secret"),
    ):
        client = TestClient(app, base_url=url)
        resp = client.post(
            "/webhook/intercom",
            content=raw_body,
            headers={"X-Hub-Signature-256": _sign(raw_body, secret)},
        )
        assert resp.status_code == 404, f"Expected 404 for {url}"

    # Rotating a tenant's webhook secret takes effect immediately.
    save_tenant_secret(tenant_rot.id, "intercom_webhook", "whsec_new_secret")
    rot_client = TestClient(app, base_url="https://rotco.example.com")
    assert (
        rot_client.post(
            "/webhook/intercom",
            content=raw_body,
            headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_old_secret")},
        ).status_code
        == 401
    )
    ok_rot = rot_client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_new_secret")},
    )
    assert ok_rot.status_code == 200
    assert ok_rot.json()["status"] == "queued"
    assert len(list_jobs()) == 1
    assert list_jobs()[0].tenant_id == tenant_rot.id


@pytest.mark.asyncio
async def test_restart_recovery_requeues_expired_lease_and_save_brief_is_idempotent(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("recover", "Recover Co")
    ticket = TicketContext(
        ticket_id="tkt-crash-1",
        customer_email="ops@recover.test",
        message_body="Crash mid-run",
        created_at=datetime.datetime(2026, 5, 10, 15, 0, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=["incident"],
    )
    brief = _make_brief(service="RecoverService", summary="Recovered cleanly")

    t0 = datetime.datetime(2026, 5, 10, 15, 0, 0, tzinfo=datetime.timezone.utc)
    job, created = enqueue_job(
        tenant_a.id,
        ticket.ticket_id,
        ticket_to_job_payload(ticket),
        max_attempts=3,
        now=t0,
    )
    assert created is True

    # Simulate a crashed worker: claim the job, persist brief partially, then never complete.
    claimed = claim_next_job("crashed-worker-1", lease_seconds=30, now=t0)
    assert claimed is not None
    assert claimed.status == "running"
    assert claimed.attempts == 1
    assert claimed.lease_owner == "crashed-worker-1"

    with tenant_context(tenant_a.id):
        db_ops.save_brief(ticket, brief)

    # Before lease expiry, recovery must NOT touch the active job.
    assert recover_expired_leases(now=t0 + datetime.timedelta(seconds=10)) == 0
    still_running = get_job(job.id)
    assert still_running is not None
    assert still_running.status == "running"

    # After lease expiry, recovery requeues the crashed job.
    t_expired = t0 + datetime.timedelta(seconds=31)
    recovered_count = recover_expired_leases(now=t_expired)
    assert recovered_count == 1

    requeued = get_job(job.id)
    assert requeued is not None
    assert requeued.status == "queued"
    assert requeued.lease_owner is None
    assert requeued.lease_expires_at is None
    assert requeued.last_error == "Recovered after expired lease"

    # Second worker retries the job (calling save_brief again) and completes cleanly.
    async def fake_ainvoke(payload):
        db_ops.save_brief(payload["ticket"], brief)
        return {
            "result_set": [{"sentry_issue_id": "REC-1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": brief,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))

    worker = JobWorker(worker_id="recovered-worker-2")
    completed = await worker.process_one_job(now=t_expired)
    assert completed is not None
    assert completed.status == "completed"
    assert completed.attempts == 2
    assert completed.last_error is None

    # save_brief idempotency guarantees exactly 1 brief and 1 ticket_review row.
    with tenant_context(tenant_a.id):
        briefs = db_ops.get_recent_briefs()
        assert len(briefs) == 1
        assert briefs[0]["ticket_id"] == "tkt-crash-1"


def test_expired_lease_at_max_attempts_transitions_to_failed(durable_mt_env):
    tenant_a, _ = create_tenant("exhaustlease", "Exhaust Lease Co")
    t0 = datetime.datetime(2026, 5, 10, 16, 0, 0, tzinfo=datetime.timezone.utc)
    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-lease-max",
        {"ticket_id": "tkt-lease-max"},
        max_attempts=1,
        now=t0,
    )
    claimed = claim_next_job("dead-worker", lease_seconds=15, now=t0)
    assert claimed is not None
    assert claimed.attempts == 1

    recovered = recover_expired_leases(now=t0 + datetime.timedelta(seconds=20))
    assert recovered == 1

    final = get_job(job.id)
    assert final is not None
    assert final.status == "failed"
    assert final.lease_owner is None
    assert final.lease_expires_at is None
    assert final.last_error == "Exceeded max attempts after lease expiry"


@pytest.mark.asyncio
async def test_retry_backoff_and_exhaustion_marks_failed_with_redacted_error(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("retryco", "Retry Co")
    ticket = TicketContext(
        ticket_id="tkt-perm-fail",
        customer_email="alice@retryco.test",
        message_body="Always fails",
        created_at=datetime.datetime(2026, 5, 10, 17, 0, 0, tzinfo=datetime.timezone.utc),
        priority="normal",
        tags=[],
    )
    t0 = datetime.datetime(2026, 5, 10, 17, 0, 0, tzinfo=datetime.timezone.utc)
    job, _ = enqueue_job(
        tenant_a.id,
        ticket.ticket_id,
        ticket_to_job_payload(ticket),
        max_attempts=3,
        now=t0,
    )

    leaked_token = "sk-ant-supersecretkey99887766"

    async def always_fail(payload):
        raise RuntimeError(
            f"Upstream auth failed for alice@retryco.test with Bearer {leaked_token}"
        )

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=always_fail))
    worker = JobWorker(worker_id="retry-worker", backoff_base_seconds=5.0)

    # Attempt 1 fails -> requeued with 5s backoff (5 * 2^0).
    after_1 = await worker.process_one_job(now=t0)
    assert after_1 is not None
    assert after_1.status == "queued"
    assert after_1.attempts == 1
    assert after_1.lease_owner is None
    assert after_1.next_run_at is not None
    assert after_1.last_error is not None
    assert leaked_token not in after_1.last_error
    assert "alice@retryco.test" not in after_1.last_error

    # Must NOT be claimable before backoff window elapses.
    assert claim_next_job("retry-worker", now=t0 + datetime.timedelta(seconds=2)) is None

    # Attempt 2 fails -> requeued with 10s backoff (5 * 2^1).
    t1 = t0 + datetime.timedelta(seconds=6)
    after_2 = await worker.process_one_job(now=t1)
    assert after_2 is not None
    assert after_2.status == "queued"
    assert after_2.attempts == 2

    # Must NOT be claimable at +5s (needs 10s).
    assert claim_next_job("retry-worker", now=t1 + datetime.timedelta(seconds=5)) is None

    # Attempt 3 fails -> permanently failed with redacted operator-visible last_error.
    t2 = t1 + datetime.timedelta(seconds=11)
    after_3 = await worker.process_one_job(now=t2)
    assert after_3 is not None
    assert after_3.status == "failed"
    assert after_3.attempts == 3
    assert after_3.lease_owner is None
    assert after_3.lease_expires_at is None
    assert after_3.next_run_at is None
    assert after_3.last_error is not None
    assert leaked_token not in after_3.last_error
    assert "alice@retryco.test" not in after_3.last_error

    # Failed job is never claimed again.
    assert claim_next_job("retry-worker", now=t2 + datetime.timedelta(hours=1)) is None


@pytest.mark.asyncio
async def test_concurrency_semaphore_bounds_parallel_jobs_and_skips_suspended_tenant(
    durable_mt_env,
):
    tenant_a, _ = create_tenant("concur", "Concur Co")
    tenant_susp, _ = create_tenant("concursusp", "Concur Suspended")

    # Enqueue 5 jobs for active tenant and 1 job for tenant that gets suspended.
    for i in range(5):
        enqueue_job(
            tenant_a.id,
            f"tkt-conc-{i}",
            {"ticket_id": f"tkt-conc-{i}"},
        )
    susp_job, _ = enqueue_job(
        tenant_susp.id,
        "tkt-susp-1",
        {"ticket_id": "tkt-susp-1"},
    )
    update_tenant_status(tenant_susp.id, "suspended")

    active_now = 0
    peak_active = 0
    executed: list[str] = []

    async def slow_executor(job):
        nonlocal active_now, peak_active
        active_now += 1
        peak_active = max(peak_active, active_now)
        try:
            await asyncio.sleep(0.05)
            executed.append(job.ticket_id)
        finally:
            active_now -= 1

    worker = JobWorker(
        worker_id="conc-worker",
        max_concurrency=2,
        poll_interval_seconds=0.02,
        executor=slow_executor,
    )
    await worker.start()
    try:
        deadline = time.monotonic() + 5.0
        while len(executed) < 5 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        # Allow completion writes to settle.
        await asyncio.sleep(0.05)
    finally:
        await worker.stop()

    assert len(executed) == 5
    assert peak_active == 2
    assert all(j.status == "completed" for j in list_jobs(tenant_id=tenant_a.id))

    # Suspended tenant's job must remain untouched in queued state.
    susp_after = get_job(susp_job.id)
    assert susp_after is not None
    assert susp_after.status == "queued"
    assert susp_after.attempts == 0


@pytest.mark.asyncio
async def test_worker_sse_events_are_strictly_isolated_per_tenant(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("ssejoba", "SSE Job Alpha")
    tenant_b, _ = create_tenant("ssejobb", "SSE Job Beta")

    gen_a = stream.event_generator(tenant_id=tenant_a.id)
    gen_b = stream.event_generator(tenant_id=tenant_b.id)
    assert await gen_a.__anext__() == ": connected\n\n"
    assert await gen_b.__anext__() == ": connected\n\n"

    brief_a = _make_brief(service="AlphaSSE", summary="Alpha isolated SSE")
    ticket_ok = TicketContext(
        ticket_id="tkt-sse-ok",
        customer_email="a@ssejoba.test",
        message_body="Need help",
        created_at=datetime.datetime(2026, 5, 10, 18, 0, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=[],
    )
    enqueue_job(tenant_a.id, ticket_ok.ticket_id, ticket_to_job_payload(ticket_ok))

    async def ok_ainvoke(payload):
        return {
            "result_set": [{"id": "r1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": brief_a,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=ok_ainvoke))
    worker = JobWorker(worker_id="sse-worker", backoff_base_seconds=0.0)
    processed = await worker.process_one_job()
    assert processed is not None
    assert processed.status == "completed"

    ok_events = []
    for _ in range(6):
        raw = await asyncio.wait_for(gen_a.__anext__(), timeout=1.0)
        parsed = json.loads(raw.removeprefix("data: ").strip())
        assert parsed["tenant_id"] == tenant_a.id
        assert parsed["ticket_id"] == "tkt-sse-ok"
        ok_events.append(parsed["event"])

    assert ok_events == [
        "started",
        "sources_checked",
        "coral_done",
        "signal_done",
        "synthesis_done",
        "completed",
    ]
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    # Now verify failure SSE event also reaches ONLY Tenant A and NEVER Tenant B.
    ticket_err = TicketContext(
        ticket_id="tkt-sse-err",
        customer_email="a@ssejoba.test",
        message_body="Boom",
        created_at=datetime.datetime(2026, 5, 10, 18, 5, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=[],
    )
    enqueue_job(
        tenant_a.id,
        ticket_err.ticket_id,
        ticket_to_job_payload(ticket_err),
        max_attempts=1,
    )

    async def err_ainvoke(payload):
        raise RuntimeError("fatal failure with Bearer sk-secret-token-12345678")

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=err_ainvoke))
    failed = await worker.process_one_job()
    assert failed is not None
    assert failed.status == "failed"

    err_events = []
    for _ in range(3):
        raw = await asyncio.wait_for(gen_a.__anext__(), timeout=1.0)
        parsed = json.loads(raw.removeprefix("data: ").strip())
        assert parsed["tenant_id"] == tenant_a.id
        assert parsed["ticket_id"] == "tkt-sse-err"
        if parsed["event"] == "error":
            assert "sk-secret-token-12345678" not in parsed["message"]
        err_events.append(parsed["event"])

    assert err_events == ["started", "sources_checked", "error"]
    for q in stream.subscribers_by_tenant[tenant_b.id]:
        assert q.empty()

    await gen_a.aclose()
    await gen_b.aclose()


@pytest.mark.asyncio
async def test_coral_query_async_and_bounded_executor(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_MODE", False)

    active = 0
    peak = 0

    class FakeProc:
        def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0):
            self._stdout = stdout
            self._stderr = stderr
            self.returncode = None
            self._final_rc = returncode
            self.killed = False

        async def communicate(self):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.03)
                self.returncode = self._final_rc
                return self._stdout, self._stderr
            finally:
                active -= 1

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_create_subprocess(*cmd, **kwargs):
        return FakeProc(json.dumps([{"ok": True}]).encode("utf-8"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess)

    results = await asyncio.gather(
        coral_client.coral_query_async("SELECT 1"),
        coral_client.coral_query_async("SELECT 2"),
        coral_client.coral_query_async("SELECT 3"),
        coral_client.coral_query_async("SELECT 4"),
    )
    assert all(r == [{"ok": True}] for r in results)
    assert peak <= coral_client.CORAL_EXECUTOR_MAX_WORKERS

    # Verify dedicated bounded executor runs on nexus-coral thread pool (not default pool).
    observed_threads: list[str] = []

    def fake_sync_query(sql, params=None):
        observed_threads.append(threading.current_thread().name)
        return [{"sql": sql}]

    monkeypatch.setattr(coral_client, "coral_query", fake_sync_query)
    res = await coral_client.coral_query_in_executor("SELECT 42")
    assert res == [{"sql": "SELECT 42"}]
    assert observed_threads and observed_threads[0].startswith("nexus-coral")


@pytest.mark.asyncio
async def test_coral_query_async_timeout_kills_process_and_retries(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_MODE", False)

    procs: list[object] = []

    class HangingThenOkProc:
        def __init__(self, should_hang: bool):
            self._should_hang = should_hang
            self.returncode = None
            self.killed = False

        async def communicate(self):
            if self._should_hang:
                await asyncio.sleep(5.0)
            self.returncode = 0
            return json.dumps([{"recovered": True}]).encode("utf-8"), b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_create_subprocess(*cmd, **kwargs):
        proc = HangingThenOkProc(should_hang=len(procs) == 0)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess)

    result = await coral_client.coral_query_async(
        "SELECT 1",
        timeout=0.02,
        max_attempts=2,
        backoff_delays=(0.01,),
    )
    assert result == [{"recovered": True}]
    assert len(procs) == 2
    assert procs[0].killed is True


@pytest.mark.asyncio
async def test_worker_start_recovers_expired_leases_automatically(durable_mt_env):
    tenant_a, _ = create_tenant("bootrec", "Boot Recover Co")
    past = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-boot-1",
        {"ticket_id": "tkt-boot-1"},
        max_attempts=3,
        now=past,
    )
    claimed = claim_next_job("old-dead-worker", lease_seconds=10, now=past)
    assert claimed is not None
    assert claimed.status == "running"

    ran = asyncio.Event()

    async def fake_exec(rec):
        ran.set()

    worker = JobWorker(
        worker_id="fresh-boot-worker",
        poll_interval_seconds=0.02,
        executor=fake_exec,
    )
    recovered = await worker.start()
    try:
        assert recovered == 1
        await asyncio.wait_for(ran.wait(), timeout=2.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            current = get_job(job.id)
            if current is not None and current.status == "completed":
                break
            await asyncio.sleep(0.02)
    finally:
        await worker.stop()

    final = get_job(job.id)
    assert final is not None
    assert final.status == "completed"
    assert final.attempts == 2


def test_production_mode_rejects_demo_secret_and_unstarted_worker_readiness(
    durable_mt_env,
    monkeypatch,
):
    monkeypatch.setattr(settings, "PRODUCTION_MODE", True)
    tenant_a, _ = create_tenant("prodco", "Prod Co")
    save_tenant_secret(tenant_a.id, "intercom_webhook", "demo_secret")

    app = create_app()
    client = TestClient(app, base_url="https://prodco.example.com")

    # Even if stored per-tenant secret is literally "demo_secret", production fails closed.
    raw_body = _intercom_payload("tkt-prod-1")
    resp = client.post(
        "/webhook/intercom",
        content=raw_body,
        headers={"X-Hub-Signature-256": _sign(raw_body, "demo_secret")},
    )
    assert resp.status_code == 401
    assert list_jobs() == []

    # In production, /ready fails closed (503) if lifespan/worker has not started.
    ready_resp = client.get("/ready")
    assert ready_resp.status_code == 503
    assert ready_resp.json()["checks"]["worker"]["ok"] is False
    assert ready_resp.json()["checks"]["worker"]["detail"] == "not_started"


def test_lifespan_worker_end_to_end_and_ready_health_check(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("liveworker", "Live Worker Co")
    save_tenant_secret(tenant_a.id, "intercom_webhook", "whsec_live_worker")
    brief = _make_brief(service="LiveWorkerService", summary="Processed by lifespan worker")

    async def fake_ainvoke(payload):
        db_ops.save_brief(payload["ticket"], brief)
        return {
            "result_set": [{"sentry_issue_id": "LW-1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": brief,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_ainvoke))

    app = create_app()
    with TestClient(app, base_url="https://liveworker.example.com") as client:
        # /ready reports live running worker.
        ready_resp = client.get("/ready")
        assert ready_resp.status_code == 200
        worker_check = ready_resp.json()["checks"]["worker"]
        assert worker_check["ok"] is True
        assert worker_check["detail"] == "running"
        assert worker_check["running"] is True
        assert worker_check["max_concurrency"] == settings.JOB_MAX_CONCURRENCY

        # Post signed webhook -> returns 200 queued -> background worker completes it automatically.
        raw_body = _intercom_payload("tkt-live-1")
        hook_resp = client.post(
            "/webhook/intercom",
            content=raw_body,
            headers={"X-Hub-Signature-256": _sign(raw_body, "whsec_live_worker")},
        )
        assert hook_resp.status_code == 200
        assert hook_resp.json()["status"] == "queued"

        deadline = time.monotonic() + 5.0
        job = None
        while time.monotonic() < deadline:
            job = get_job_by_ticket(tenant_a.id, "tkt-live-1")
            if job is not None and job.status == "completed":
                break
            time.sleep(0.02)

        assert job is not None
        assert job.status == "completed"
        with tenant_context(tenant_a.id):
            briefs = db_ops.get_recent_briefs()
            assert len(briefs) == 1
            assert briefs[0]["affected_service"] == "LiveWorkerService"

        # If worker stops while app is running, /ready fails with 503.
        app.state.job_worker._running = False
        unhealthy = client.get("/ready")
        assert unhealthy.status_code == 503
        assert unhealthy.json()["checks"]["worker"]["ok"] is False
        assert unhealthy.json()["checks"]["worker"]["detail"] == "stopped"

    # When JOB_WORKER_ENABLED=False, /ready reports disabled and stays 200.
    monkeypatch.setattr(settings, "JOB_WORKER_ENABLED", False)
    disabled_app = create_app()
    with TestClient(disabled_app, base_url="https://liveworker.example.com") as client:
        disabled_ready = client.get("/ready")
        assert disabled_ready.status_code == 200
        assert disabled_ready.json()["checks"]["worker"]["ok"] is True
        assert disabled_ready.json()["checks"]["worker"]["detail"] == "disabled"
        assert disabled_ready.json()["checks"]["worker"]["running"] is False


def test_stale_attempt_fencing_blocks_clobbering_even_for_same_worker(durable_mt_env):
    tenant_a, _ = create_tenant("fenceco", "Fence Co")
    t0 = datetime.datetime(2026, 6, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-fence-1",
        {"ticket_id": "tkt-fence-1"},
        max_attempts=3,
        now=t0,
    )

    # Attempt 1 claimed by worker-1, then expires and is reclaimed by the SAME worker-1 as attempt 2.
    attempt_1 = claim_next_job("worker-1", lease_seconds=10, now=t0)
    assert attempt_1 is not None
    assert attempt_1.attempts == 1

    t1 = t0 + datetime.timedelta(seconds=20)
    assert recover_expired_leases(now=t1) == 1

    attempt_2 = claim_next_job("worker-1", lease_seconds=30, now=t1)
    assert attempt_2 is not None
    assert attempt_2.attempts == 2
    assert attempt_2.lease_owner == "worker-1"

    # Stale attempt 1 cannot extend, fail, or complete attempt 2's running lease.
    assert (
        extend_lease(
            job.id,
            "worker-1",
            expected_attempts=1,
            lease_seconds=60,
            now=t1 + datetime.timedelta(seconds=5),
        )
        is False
    )
    after_stale_fail = fail_job(
        job.id,
        "stale attempt 1 failed",
        worker_id="worker-1",
        expected_attempts=1,
        now=t1 + datetime.timedelta(seconds=5),
    )
    assert after_stale_fail.status == "running"
    assert after_stale_fail.attempts == 2
    assert after_stale_fail.lease_owner == "worker-1"

    after_stale_complete = complete_job(
        job.id,
        worker_id="worker-1",
        expected_attempts=1,
        now=t1 + datetime.timedelta(seconds=5),
    )
    assert after_stale_complete is not None
    assert after_stale_complete.status == "running"
    assert after_stale_complete.attempts == 2

    # Wrong worker_id is also fenced out for attempt 2.
    after_wrong_owner = complete_job(
        job.id,
        worker_id="worker-other",
        expected_attempts=2,
        now=t1 + datetime.timedelta(seconds=6),
    )
    assert after_wrong_owner is not None
    assert after_wrong_owner.status == "running"

    # Legitimate attempt 2 completion succeeds.
    done = complete_job(
        job.id,
        worker_id="worker-1",
        expected_attempts=2,
        now=t1 + datetime.timedelta(seconds=7),
    )
    assert done is not None
    assert done.status == "completed"
    assert done.attempts == 2

    # Stale attempt 1 fail_job cannot overwrite a completed job either.
    still_done = fail_job(
        job.id,
        "late failure from attempt 1",
        worker_id="worker-1",
        expected_attempts=1,
        now=t1 + datetime.timedelta(seconds=8),
    )
    assert still_done.status == "completed"
    assert still_done.last_error is None


@pytest.mark.asyncio
async def test_periodic_lease_renewal_keeps_lease_fresh_during_slow_executor(
    durable_mt_env,
):
    tenant_a, _ = create_tenant("renewco", "Renew Co")
    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-renew-1",
        {"ticket_id": "tkt-renew-1"},
    )

    observed_expiries: list[str] = []

    async def slow_executor(claimed_job):
        first_row = get_job(claimed_job.id)
        assert first_row is not None and first_row.lease_expires_at is not None
        observed_expiries.append(first_row.lease_expires_at)
        await asyncio.sleep(0.12)
        second_row = get_job(claimed_job.id)
        assert second_row is not None and second_row.lease_expires_at is not None
        observed_expiries.append(second_row.lease_expires_at)

    worker = JobWorker(
        worker_id="renew-worker",
        lease_seconds=2,
        lease_renew_interval_seconds=0.03,
        executor=slow_executor,
    )
    final = await worker.process_one_job()
    assert final is not None
    assert final.status == "completed"
    assert len(observed_expiries) == 2
    assert observed_expiries[1] > observed_expiries[0]


@pytest.mark.asyncio
async def test_transient_complete_job_failure_retries_without_rerunning_pipeline_or_error_sse(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("bookkeep", "Bookkeep Co")
    gen_a = stream.event_generator(tenant_id=tenant_a.id)
    assert await gen_a.__anext__() == ": connected\n\n"

    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-bookkeep-1",
        {"ticket_id": "tkt-bookkeep-1"},
        max_attempts=3,
    )

    pipeline_runs = 0

    async def ok_executor(claimed_job):
        nonlocal pipeline_runs
        pipeline_runs += 1

    real_complete_job = worker_module.complete_job
    complete_calls = 0

    def flaky_complete_job(*args, **kwargs):
        nonlocal complete_calls
        complete_calls += 1
        if complete_calls < 3:
            raise sqlite3.OperationalError("database is locked")
        return real_complete_job(*args, **kwargs)

    fail_calls = 0
    real_fail_job = worker_module.fail_job

    def spy_fail_job(*args, **kwargs):
        nonlocal fail_calls
        fail_calls += 1
        return real_fail_job(*args, **kwargs)

    monkeypatch.setattr(worker_module, "complete_job", flaky_complete_job)
    monkeypatch.setattr(worker_module, "fail_job", spy_fail_job)

    worker = JobWorker(worker_id="bookkeep-worker", executor=ok_executor)
    result = await worker.process_one_job()

    assert result is not None
    assert result.status == "completed"
    assert pipeline_runs == 1
    assert complete_calls == 3
    assert fail_calls == 0
    for q in stream.subscribers_by_tenant[tenant_a.id]:
        assert q.empty()

    await gen_a.aclose()


@pytest.mark.asyncio
async def test_cancelled_error_releases_job_lease_immediately(durable_mt_env):
    tenant_a, _ = create_tenant("cancelco", "Cancel Co")
    job, _ = enqueue_job(
        tenant_a.id,
        "tkt-cancel-1",
        {"ticket_id": "tkt-cancel-1"},
        max_attempts=2,
    )

    started = asyncio.Event()

    async def blocking_executor(claimed_job):
        started.set()
        await asyncio.sleep(30.0)

    worker = JobWorker(
        worker_id="cancel-worker",
        lease_seconds=120,
        executor=blocking_executor,
    )
    run_task = asyncio.create_task(worker.process_one_job())
    await asyncio.wait_for(started.wait(), timeout=2.0)

    running_row = get_job(job.id)
    assert running_row is not None
    assert running_row.status == "running"
    assert running_row.attempts == 1
    assert running_row.lease_owner == "cancel-worker"

    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task

    # Lease must be released immediately without waiting for the 120s lease expiry
    # and without consuming a retry attempt.
    released = get_job(job.id)
    assert released is not None
    assert released.status == "queued"
    assert released.attempts == 0
    assert released.lease_owner is None
    assert released.lease_expires_at is None
    assert released.last_error == "Cancelled during worker shutdown"

    # Another worker can reclaim it immediately.
    reclaimed = claim_next_job("replacement-worker")
    assert reclaimed is not None
    assert reclaimed.id == job.id
    assert reclaimed.attempts == 1


def test_webhook_rejects_whitespace_and_null_ticket_id_and_trims_valid_id(
    durable_mt_env,
):
    tenant_a, _ = create_tenant("trimco", "Trim Co")
    save_tenant_secret(tenant_a.id, "intercom_webhook", "whsec_trim_secret")
    app = create_app()
    client = TestClient(app, base_url="https://trimco.example.com")

    for bad_id in ("   ", "", None):
        payload = {
            "data": {
                "item": {
                    "id": bad_id,
                    "user": {"email": "u@trimco.test"},
                    "conversation_message": {"body": "Help"},
                    "created_at": "2026-05-10T14:38:00+00:00",
                    "tags": {"tags": []},
                }
            }
        }
        raw = json.dumps(payload).encode("utf-8")
        resp = client.post(
            "/webhook/intercom",
            content=raw,
            headers={"X-Hub-Signature-256": _sign(raw, "whsec_trim_secret")},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Missing required field: id"

    assert list_jobs() == []

    # Padded non-empty ticket_id is trimmed consistently across response and durable job.
    padded_raw = _intercom_payload("  tkt-trimmed-42  ")
    ok_resp = client.post(
        "/webhook/intercom",
        content=padded_raw,
        headers={"X-Hub-Signature-256": _sign(padded_raw, "whsec_trim_secret")},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["ticket_id"] == "tkt-trimmed-42"
    stored = get_job_by_ticket(tenant_a.id, "tkt-trimmed-42")
    assert stored is not None
    assert stored.ticket_id == "tkt-trimmed-42"
    assert stored.payload["ticket_id"] == "tkt-trimmed-42"


@pytest.mark.asyncio
async def test_recovered_rerun_emits_canonical_persisted_brief_in_completed_sse(
    durable_mt_env,
    monkeypatch,
):
    tenant_a, _ = create_tenant("canonco", "Canon Co")
    gen_a = stream.event_generator(tenant_id=tenant_a.id)
    assert await gen_a.__anext__() == ": connected\n\n"

    ticket = TicketContext(
        ticket_id="tkt-canon-1",
        customer_email="user@canonco.test",
        message_body="Checkout timeout",
        created_at=datetime.datetime(2026, 5, 10, 14, 0, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=[],
    )
    persisted_brief = _make_brief(
        service="OriginalPersistedService",
        summary="Original persisted summary from attempt 1",
        confidence=95,
    )
    rerun_brief = _make_brief(
        service="DifferentRerunService",
        summary="Different summary produced by attempt 2",
        confidence=71,
    )

    # Attempt 1 already persisted the canonical brief before crashing.
    with tenant_context(tenant_a.id):
        db_ops.save_brief(ticket, persisted_brief)

    async def fake_rerun_ainvoke(payload):
        # Attempt 2 calls save_brief (INSERT OR IGNORE keeps persisted_brief) and returns rerun_brief.
        db_ops.save_brief(payload["ticket"], rerun_brief)
        return {
            "result_set": [{"sentry_issue_id": "CANON-1"}],
            "sentry_signal": SimpleNamespace(found=True),
            "slack_signal": SimpleNamespace(found=False),
            "deploy_signal": SimpleNamespace(found=False),
            "linear_signal": SimpleNamespace(found=False),
            "brief": rerun_brief,
        }

    monkeypatch.setattr(webhook, "nexus_graph", SimpleNamespace(ainvoke=fake_rerun_ainvoke))
    await webhook.run_pipeline(ticket, tenant_id=tenant_a.id)

    events = []
    for _ in range(6):
        raw = await asyncio.wait_for(gen_a.__anext__(), timeout=1.0)
        events.append(json.loads(raw.removeprefix("data: ").strip()))

    assert events[-2]["event"] == "synthesis_done"
    assert events[-2]["confidence_pct"] == 95
    assert events[-1]["event"] == "completed"
    assert events[-1]["brief"]["affected_service"] == "OriginalPersistedService"
    assert events[-1]["brief"]["summary"] == "Original persisted summary from attempt 1"

    await gen_a.aclose()


@pytest.mark.asyncio
async def test_coral_query_async_empty_backoff_delays_and_cancellation_reaps_process(
    monkeypatch,
):
    monkeypatch.setattr(settings, "DEMO_MODE", False)

    # 1. Empty backoff_delays=() retries on timeout without raising IndexError.
    timeout_procs: list[object] = []

    class TimeoutThenOkProc:
        def __init__(self, should_timeout: bool):
            self._should_timeout = should_timeout
            self.returncode = None
            self.killed = False
            self.waited = False

        async def communicate(self):
            if self._should_timeout:
                await asyncio.sleep(5.0)
            self.returncode = 0
            return json.dumps([{"ok": "empty_backoff"}]).encode("utf-8"), b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.waited = True
            return self.returncode

    async def fake_timeout_exec(*cmd, **kwargs):
        proc = TimeoutThenOkProc(should_timeout=len(timeout_procs) == 0)
        timeout_procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_timeout_exec)
    res = await coral_client.coral_query_async(
        "SELECT 1",
        timeout=0.02,
        max_attempts=2,
        backoff_delays=(),
    )
    assert res == [{"ok": "empty_backoff"}]
    assert len(timeout_procs) == 2
    assert timeout_procs[0].killed is True
    assert timeout_procs[0].waited is True

    # 2. Cancellation kills and reaps the child subprocess before re-raising CancelledError.
    started = asyncio.Event()
    cancel_procs: list[object] = []

    class HangingCancelProc:
        def __init__(self):
            self.returncode = None
            self.killed = False
            self.waited = False

        async def communicate(self):
            started.set()
            await asyncio.sleep(30.0)
            return b"[]", b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.waited = True
            return self.returncode

    async def fake_cancel_exec(*cmd, **kwargs):
        proc = HangingCancelProc()
        cancel_procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cancel_exec)
    task = asyncio.create_task(coral_client.coral_query_async("SELECT 2", timeout=30.0))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(cancel_procs) == 1
    assert cancel_procs[0].killed is True
    assert cancel_procs[0].waited is True
