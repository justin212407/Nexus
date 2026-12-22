"""Tests for ADR 0012 scale adapters: pluggable SSE event bus and SQLite-to-Postgres migration."""

from __future__ import annotations

import asyncio
import datetime
import gc
import importlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from fastapi import HTTPException
import pytest

from api import stream
from api.event_bus import (
    InMemoryEventBus,
    REDIS_CHANNEL_PREFIX,
    RedisPubSubEventBus,
    SSEEventBus,
    create_event_bus,
)
from db import ops
from db.session import get_session
from models.brief import TechnicalBrief
from models.ticket import TicketContext
from scripts import migrate_sqlite_to_postgres as pg_mig
from tenants.context import TenantContext, reset_current_tenant, set_current_tenant
from tenants.quotas import TenantQuotaLimits
from tenants.service import create_tenant, tenant_db_path


# ---------------------------------------------------------------------------
# In-memory multi-instance FakeRedisBroker for cross-process SSE fan-out tests
# ---------------------------------------------------------------------------


class FakeRedisPubSub:
    """Minimal async Redis pub/sub connection backed by FakeRedisBroker."""

    def __init__(self, broker: FakeRedisBroker) -> None:
        self._broker = broker
        self._channels: set[str] = set()
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._closed = False

    async def subscribe(self, *channels: str) -> None:
        for channel in channels:
            self._channels.add(channel)
            self._broker._register(channel, self)

    async def unsubscribe(self, *channels: str) -> None:
        targets = channels if channels else tuple(self._channels)
        for channel in targets:
            self._channels.discard(channel)
            self._broker._unregister(channel, self)

    def _enqueue(self, message: dict[str, Any]) -> None:
        if not self._closed:
            self._queue.put_nowait(message)

    async def get_message(
        self,
        ignore_subscribe_messages: bool = True,
        timeout: float | None = 0.0,
    ) -> dict[str, Any] | None:
        if self._closed:
            return None
        try:
            if timeout is None:
                msg = await self._queue.get()
            else:
                msg = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        if msg is None:
            return None
        if ignore_subscribe_messages and msg.get("type") in {"subscribe", "unsubscribe"}:
            return None
        return msg

    async def close(self) -> None:
        self._closed = True
        for channel in tuple(self._channels):
            self._broker._unregister(channel, self)
        self._channels.clear()
        self._queue.put_nowait(None)


class FakeRedisClient:
    """Minimal async Redis client exposing publish() and pubsub()."""

    def __init__(self, broker: FakeRedisBroker) -> None:
        self._broker = broker

    async def publish(self, channel: str, message: str | bytes) -> int:
        return await self._broker.publish(channel, message)

    def pubsub(self) -> FakeRedisPubSub:
        return FakeRedisPubSub(self._broker)


class FakeRedisBroker:
    """In-memory multi-instance pub/sub broker simulating a shared Redis server."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[FakeRedisPubSub]] = {}

    def new_client(self) -> FakeRedisClient:
        return FakeRedisClient(self)

    def _register(self, channel: str, pubsub: FakeRedisPubSub) -> None:
        self._subscribers.setdefault(channel, set()).add(pubsub)

    def _unregister(self, channel: str, pubsub: FakeRedisPubSub) -> None:
        bucket = self._subscribers.get(channel)
        if bucket is not None:
            bucket.discard(pubsub)
            if not bucket:
                self._subscribers.pop(channel, None)

    def subscribed_channels(self) -> set[str]:
        return set(self._subscribers.keys())

    async def publish(self, channel: str, message: str | bytes) -> int:
        targets = tuple(self._subscribers.get(channel, ()))
        for pubsub in targets:
            pubsub._enqueue(
                {
                    "type": "message",
                    "channel": channel,
                    "data": message,
                }
            )
        return len(targets)

    async def inject_raw(self, channel: str, raw_message: Any) -> int:
        targets = tuple(self._subscribers.get(channel, ()))
        for pubsub in targets:
            pubsub._enqueue(raw_message)
        return len(targets)


# ---------------------------------------------------------------------------
# Postgres-compatible DB-API test harness backed by SQLite with real FK checks
# ---------------------------------------------------------------------------


def _translate_pg_sql_for_harness(sql: str) -> str:
    """Translate PostgreSQL-specific DDL defaults and %s placeholders for SQLite harness."""
    translated = re.sub(
        r"\bBIGINT\s+GENERATED\s+BY\s+DEFAULT\s+AS\s+IDENTITY\b",
        "INTEGER",
        sql,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"DEFAULT\s*\(to_char\([^)]*\)\)",
        "DEFAULT CURRENT_TIMESTAMP",
        translated,
        flags=re.IGNORECASE,
    )
    # Replace DB-API %s placeholders with SQLite ? placeholders.
    translated = translated.replace("%s", "?")
    return translated


class FakePostgresCursor:
    """DB-API cursor supporting %s placeholders against a real FK-enforced relational DB."""

    def __init__(self, sqlite_cursor: sqlite3.Cursor) -> None:
        self._cur = sqlite_cursor

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> FakePostgresCursor:
        translated = _translate_pg_sql_for_harness(sql)
        if params is None:
            self._cur.execute(translated)
        else:
            self._cur.execute(translated, params)
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._cur.fetchall()

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._cur.fetchone()

    def close(self) -> None:
        self._cur.close()


class FakePostgresConnection:
    """Injectable Postgres-compatible DB-API connection for live migration & parity tests."""

    paramstyle = "pyformat"

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:")
        self._conn.execute("PRAGMA foreign_keys = ON")

    def cursor(self) -> FakePostgresCursor:
        return FakePostgresCursor(self._conn.cursor())

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


# ---------------------------------------------------------------------------
# Helpers for real populated tenant SQLite fixtures
# ---------------------------------------------------------------------------


def _make_ticket(ticket_id: str, email: str, body: str) -> TicketContext:
    return TicketContext(
        ticket_id=ticket_id,
        customer_email=email,
        message_body=body,
        created_at=datetime.datetime(2026, 6, 15, 10, 30, 0, tzinfo=datetime.timezone.utc),
        priority="urgent",
        tags=["billing", "checkout"],
    )


def _make_brief(service: str, summary: str, linear_id: str | None = "LIN-9001") -> TechnicalBrief:
    return TechnicalBrief(
        root_cause="known_bug",
        confidence_pct=93,
        severity="high",
        affected_service=service,
        affected_users=42,
        summary=summary,
        signals_used=["sentry", "slack", "deploy"],
        causal_chain=[
            "10:12 - deploy 9c4d1e2 rolled out",
            "10:15 - NullPointerException in PaymentService",
        ],
        engineer_summary=f"Service {service} hit O'Brien's edge case\\path\nline2",
        draft_customer_response="We're fixing your checkout issue 🔥 café 日本語",
        recommended_action="Rollback deploy 9c4d1e2",
        linear_issue_id=linear_id,
    )


def _populate_real_tenant_db(
    slug: str,
    display_name: str,
    *,
    shared_ticket_id: str = "tkt_001",
    shared_request_id: str = "req_001",
    email_domain: str = "acme.example",
) -> tuple[str, Path]:
    record, _ = create_tenant(slug, display_name)
    db_file = tenant_db_path(record.id)
    token = set_current_tenant(
        TenantContext(
            tenant_id=record.id,
            slug=record.slug,
            status=record.status,
            db_path=db_file,
        )
    )
    try:
        # Ticket 1: rich data including quotes, backslashes, newlines, Unicode/emoji, SQLi payload.
        ticket_1 = _make_ticket(
            shared_ticket_id,
            f"sarah.o'brien@{email_domain}",
            "O'Brien's checkout failed with path C:\\app\\pay\n'; DROP TABLE incidents; -- 🔥 café 日本語",
        )
        brief_1 = _make_brief(
            f"PaymentService-{slug}",
            f"Checkout NPE for {display_name}: 'quoted' \\backslash\nnewline 🚀",
            linear_id="LIN-101",
        )
        ops.save_brief(ticket_1, brief_1)
        ops.log_dispatch(shared_ticket_id, True)

        # Ticket 2: exercises NULL columns (linear_issue_id, signals_used, resolved_at).
        ticket_2 = _make_ticket(
            f"tkt_nulls_{slug}",
            f"ops@{email_domain}",
            "Intermittent timeout without linked Linear issue",
        )
        brief_2 = _make_brief(
            f"SearchService-{slug}",
            "Timeout spike in search index",
            linear_id=None,
        )
        ops.save_brief(ticket_2, brief_2)

        # Populate signals_used on ticket 1 and add review_actions rows.
        with get_session() as conn:
            conn.execute(
                "UPDATE incidents SET signals_used = ? WHERE ticket_id = ?",
                (json.dumps({"sentry": True, "note": "raw 'json' \\test"}), shared_ticket_id),
            )
            conn.execute(
                """INSERT INTO review_actions
                   (request_id, ticket_id, action, content, destination, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    shared_request_id,
                    shared_ticket_id,
                    "send_customer",
                    "Hi Sarah's team - fixing now!\nDetails: C:\\logs\\run.txt '; DELETE FROM incidents; --",
                    "intercom",
                    "2026-06-15T10:35:00.123Z",
                ),
            )
            conn.execute(
                """INSERT INTO review_actions
                   (request_id, ticket_id, action, content, destination, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    f"req_note_{slug}",
                    f"tkt_nulls_{slug}",
                    "post_internal",
                    "Investigating latency for 日本語 workspace",
                    "slack",
                    "2026-06-15T10:36:00.456Z",
                ),
            )
    finally:
        reset_current_tenant(token)

    return record.id, db_file


def _sqlite_online_backup(src_path: Path, dst_path: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dst_path


# ---------------------------------------------------------------------------
# Part 1: Pluggable SSE Event Bus tests (InMemoryEventBus + RedisPubSubEventBus)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_in_memory_bus_default_compatibility_and_sync_quota(monkeypatch):
    monkeypatch.delenv("SSE_BUS_BACKEND", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    stream.subscribers_by_tenant.clear()
    previous_bus = stream.set_event_bus(None)
    try:
        bus = stream.get_event_bus()
        assert isinstance(bus, InMemoryEventBus)
        assert isinstance(bus, SSEEventBus)
        assert bus.subscribers_by_tenant is stream.subscribers_by_tenant
        assert stream._subscribers is stream.subscribers_by_tenant

        tenant_a, _ = create_tenant("busalpha", "Bus Alpha")
        tenant_b, _ = create_tenant("busbeta", "Bus Beta")

        q_a: asyncio.Queue = asyncio.Queue(maxsize=2)
        q_b: asyncio.Queue = asyncio.Queue(maxsize=2)
        bus.subscribe(tenant_a.id, q_a)
        bus.subscribe(tenant_b.id, q_b)
        assert stream.active_sse_connection_count(tenant_a.id) == 1
        assert stream.active_sse_connection_count(tenant_b.id) == 1

        # Tenant isolation.
        delivered = await stream.broadcast(
            {"event": "started", "ticket_id": "t-1"},
            tenant_id=tenant_a.id,
        )
        assert delivered == 1
        assert q_a.get_nowait()["ticket_id"] == "t-1"
        assert q_b.empty()

        # Queue-full backpressure emits sync_required + latest event.
        await stream.broadcast({"event": "started", "ticket_id": "t-2"}, tenant_id=tenant_a.id)
        await stream.broadcast({"event": "started", "ticket_id": "t-3"}, tenant_id=tenant_a.id)
        await stream.broadcast({"event": "completed", "ticket_id": "t-4"}, tenant_id=tenant_a.id)
        first = q_a.get_nowait()
        second = q_a.get_nowait()
        assert first == {
            "event": "sync_required",
            "ticket_id": "t-4",
            "tenant_id": tenant_a.id,
        }
        assert second["event"] == "completed"
        assert second["ticket_id"] == "t-4"

        bus.unsubscribe(tenant_a.id, q_a)
        bus.unsubscribe(tenant_b.id, q_b)
        assert stream.subscribers_by_tenant == {}

        # Synchronous SSE quota reservation via stream.stream() enforces max_sse_connections=1.
        monkeypatch.setattr(
            stream,
            "get_tenant_quota_limits",
            lambda _tid: TenantQuotaLimits(
                plan_tier="free",
                daily_webhook_limit=250,
                monthly_ticket_limit=1000,
                max_sse_connections=1,
            ),
        )
        token = set_current_tenant(
            TenantContext(
                tenant_id=tenant_a.id,
                slug=tenant_a.slug,
                status=tenant_a.status,
                db_path=tenant_db_path(tenant_a.id),
            )
        )
        try:
            resp = await stream.stream(session=None)
            assert stream.active_sse_connection_count(tenant_a.id) == 1
            with pytest.raises(HTTPException) as exc_info:
                await stream.stream(session=None)
            assert exc_info.value.status_code == 429
            assert exc_info.value.headers == {"Retry-After": "30"}

            # Closing tracked stream releases the reserved slot synchronously.
            await resp.body_iterator.aclose()
            assert stream.active_sse_connection_count(tenant_a.id) == 0

            # Even if dropped/GC'd without iterating, weakref.finalize releases the slot.
            resp2 = await stream.stream(session=None)
            assert stream.active_sse_connection_count(tenant_a.id) == 1
            del resp2
            gc.collect()
            assert stream.active_sse_connection_count(tenant_a.id) == 0
        finally:
            reset_current_tenant(token)
    finally:
        stream.subscribers_by_tenant.clear()
        stream.set_event_bus(previous_bus)


@pytest.mark.asyncio
async def test_redis_bus_cross_instance_fanout_and_strict_tenant_isolation():
    broker = FakeRedisBroker()
    bus_instance_a = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)
    bus_instance_b = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)

    tenant_a, _ = create_tenant("redisalpha", "Redis Alpha")
    tenant_b, _ = create_tenant("redisbeta", "Redis Beta")

    try:
        gen_b_tenant_a = stream.event_generator(tenant_id=tenant_a.id, bus=bus_instance_b)
        gen_b_tenant_b = stream.event_generator(tenant_id=tenant_b.id, bus=bus_instance_b)

        assert await gen_b_tenant_a.__anext__() == ": connected\n\n"
        assert await gen_b_tenant_b.__anext__() == ": connected\n\n"

        assert broker.subscribed_channels() == {
            f"{REDIS_CHANNEL_PREFIX}{tenant_a.id}",
            f"{REDIS_CHANNEL_PREFIX}{tenant_b.id}",
        }

        # Publish on Instance A via stream.broadcast -> must reach Instance B for Tenant A only!
        previous_bus = stream.set_event_bus(bus_instance_a)
        try:
            delivered = await stream.broadcast(
                {"event": "completed", "ticket_id": "cross-inst-1", "brief": {"ok": True}},
                tenant_id=tenant_a.id,
            )
        finally:
            stream.set_event_bus(previous_bus)

        assert delivered == 1
        frame = await asyncio.wait_for(gen_b_tenant_a.__anext__(), timeout=1.0)
        parsed = json.loads(frame.removeprefix("data: ").strip())
        assert parsed == {
            "event": "completed",
            "ticket_id": "cross-inst-1",
            "brief": {"ok": True},
            "tenant_id": tenant_a.id,
        }

        # Tenant B on Instance B must receive NOTHING from Tenant A's publish.
        for q in bus_instance_b.subscribers_by_tenant[tenant_b.id]:
            assert q.empty()

        # Publish to Tenant B from Instance A -> reaches Tenant B on Instance B only.
        delivered_b = await bus_instance_a.publish(
            tenant_b.id,
            {"event": "started", "ticket_id": "cross-inst-b"},
        )
        assert delivered_b == 1
        frame_b = await asyncio.wait_for(gen_b_tenant_b.__anext__(), timeout=1.0)
        parsed_b = json.loads(frame_b.removeprefix("data: ").strip())
        assert parsed_b["tenant_id"] == tenant_b.id
        assert parsed_b["ticket_id"] == "cross-inst-b"
        for q in bus_instance_b.subscribers_by_tenant[tenant_a.id]:
            assert q.empty()

        # Closing generators unsubscribes Redis channels cleanly.
        await gen_b_tenant_a.aclose()
        await gen_b_tenant_b.aclose()
        await bus_instance_b.sync_subscriptions()
        assert broker.subscribed_channels() == set()
        assert bus_instance_b.active_count(tenant_a.id) == 0
        assert bus_instance_b.active_count(tenant_b.id) == 0
    finally:
        await bus_instance_a.close()
        await bus_instance_b.close()


@pytest.mark.asyncio
async def test_redis_bus_rejects_invalid_tenant_ids_and_wildcards():
    broker = FakeRedisBroker()
    bus = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)
    try:
        malicious_tenant_ids = (
            "",
            "*",
            "ten_*",
            "tenant:evil",
            "nexus:sse:tenant:other",
            "ten_a?",
            "ten_a[0]",
            "ten_a\nten_b",
            "ten_a\r\nPUBLISH",
            "../ten_other",
            "ten with spaces",
        )
        for bad_id in malicious_tenant_ids:
            with pytest.raises(ValueError):
                bus.channel_for_tenant(bad_id)
            with pytest.raises(ValueError):
                bus.subscribe(bad_id, asyncio.Queue())
            with pytest.raises(ValueError):
                await bus.publish(bad_id, {"event": "started", "ticket_id": "t-1"})
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_redis_bus_drops_malformed_and_spoofed_payloads_without_crashing():
    broker = FakeRedisBroker()
    bus = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)
    tenant_a, _ = create_tenant("malalpha", "Mal Alpha")
    tenant_b, _ = create_tenant("malbeta", "Mal Beta")

    try:
        queue_a: asyncio.Queue = asyncio.Queue(maxsize=16)
        bus.subscribe(tenant_a.id, queue_a)
        await bus.sync_subscriptions()

        channel_a = bus.channel_for_tenant(tenant_a.id)

        # Inject malformed and cross-tenant spoofed messages directly into Redis channel.
        await broker.publish(channel_a, "{not-valid-json")
        await broker.publish(channel_a, json.dumps(["not", "an", "object"]))
        await broker.publish(channel_a, json.dumps({"tenant_id": tenant_a.id, "event": "not-dict"}))
        await broker.publish(
            channel_a,
            json.dumps({"tenant_id": tenant_a.id, "event": {"event": "started"}}),  # missing ticket_id
        )
        # Spoofed envelope claiming to belong to tenant_b on tenant_a's channel.
        await broker.publish(
            channel_a,
            json.dumps(
                {
                    "tenant_id": tenant_b.id,
                    "event": {"event": "started", "ticket_id": "spoofed-1"},
                }
            ),
        )
        # Invalid UTF-8 bytes payload.
        await broker.publish(channel_a, b"\xff\xfe\xfd")
        # Non-dict raw Redis frame.
        await broker.inject_raw(channel_a, "unexpected-raw-string")

        # Now publish a valid message -> listener must still be alive and deliver it!
        await bus.publish(tenant_a.id, {"event": "completed", "ticket_id": "valid-after-bad"})
        delivered_event = await asyncio.wait_for(queue_a.get(), timeout=1.0)
        assert delivered_event == {
            "event": "completed",
            "ticket_id": "valid-after-bad",
            "tenant_id": tenant_a.id,
        }
        assert queue_a.empty()
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_redis_bus_preserves_sync_required_backpressure():
    broker = FakeRedisBroker()
    bus_pub = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)
    bus_sub = RedisPubSubEventBus(redis_client=broker.new_client(), poll_interval=0.01)
    tenant, _ = create_tenant("backpress", "Backpressure Corp")
    try:
        slow_queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        bus_sub.subscribe(tenant.id, slow_queue)
        await bus_sub.sync_subscriptions()

        for idx in range(3):
            await bus_pub.publish(tenant.id, {"event": "started", "ticket_id": f"bp-{idx}"})

        # Wait until the 3rd event triggers queue overflow & replacement.
        deadline = asyncio.get_running_loop().time() + 1.0
        while asyncio.get_running_loop().time() < deadline:
            if slow_queue.qsize() == 2:
                # Peek via drain only once the 3rd message has been processed.
                items = [slow_queue.get_nowait(), slow_queue.get_nowait()]
                if items[0]["event"] == "sync_required":
                    assert items[0] == {
                        "event": "sync_required",
                        "ticket_id": "bp-2",
                        "tenant_id": tenant.id,
                    }
                    assert items[1] == {
                        "event": "started",
                        "ticket_id": "bp-2",
                        "tenant_id": tenant.id,
                    }
                    break
                # Put back if 3rd event hadn't arrived yet.
                for item in items:
                    slow_queue.put_nowait(item)
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Expected sync_required backpressure event over Redis pub/sub")
    finally:
        await bus_pub.close()
        await bus_sub.close()


def test_redis_bus_fails_fast_when_misconfigured_or_driver_missing(monkeypatch):
    # Missing REDIS_URL.
    monkeypatch.setenv("SSE_BUS_BACKEND", "redis")
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(RuntimeError) as exc_no_url:
        create_event_bus()
    assert "REDIS_URL" in str(exc_no_url.value)
    assert "ADR 0012" in str(exc_no_url.value)

    # REDIS_URL configured, but optional 'redis' driver not installed.
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    real_import_module = importlib.import_module

    def fake_import(name: str, package: str | None = None):
        if name == "redis.asyncio":
            raise ImportError("No module named 'redis'")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    with pytest.raises(RuntimeError) as exc_no_driver:
        create_event_bus()
    assert "pip install redis" in str(exc_no_driver.value)
    assert "ADR 0012" in str(exc_no_driver.value)

    # Unsupported backend name.
    monkeypatch.setenv("SSE_BUS_BACKEND", "kafka")
    with pytest.raises(ValueError, match="SSE_BUS_BACKEND"):
        create_event_bus()


# ---------------------------------------------------------------------------
# Part 2: SQLite-to-Postgres tenant migration tool tests
# ---------------------------------------------------------------------------


def test_sqlite_to_postgres_dry_run_and_deterministic_sql_export(tmp_path):
    tenant_id, live_db_path = _populate_real_tenant_db("pgalpha", "PG Alpha")
    backup_path = _sqlite_online_backup(live_db_path, tmp_path / "backups" / "pgalpha.db")

    # 1. Dry-run via Python API and CLI must not write output_sql.
    sql_out = tmp_path / "out" / "pgalpha.sql"
    dry_report = pg_mig.migrate_tenant_sqlite_to_postgres(
        backup_path,
        tenant_id,
        output_sql=sql_out,
        dry_run=True,
    )
    assert dry_report.dry_run is True
    assert dry_report.output_sql is None
    assert not sql_out.exists()
    assert dry_report.tables["tenant_schema_migrations"]["row_count"] >= 1
    assert dry_report.tables["incidents"]["row_count"] == 2
    assert dry_report.tables["ticket_reviews"]["row_count"] == 2
    assert dry_report.tables["review_actions"]["row_count"] == 2
    assert len(dry_report.manifest_sha256) == 64

    # 2. Export deterministic SQL twice and confirm byte-for-byte identity.
    sql_out_2 = tmp_path / "out" / "pgalpha_second.sql"
    export_1 = pg_mig.migrate_tenant_sqlite_to_postgres(
        backup_path,
        tenant_id,
        output_sql=sql_out,
    )
    export_2 = pg_mig.migrate_tenant_sqlite_to_postgres(
        backup_path,
        tenant_id,
        output_sql=sql_out_2,
    )
    assert export_1.manifest_sha256 == dry_report.manifest_sha256
    assert export_2.manifest_sha256 == dry_report.manifest_sha256

    sql_text_1 = sql_out.read_text(encoding="utf-8")
    sql_text_2 = sql_out_2.read_text(encoding="utf-8")
    assert sql_text_1 == sql_text_2

    # Verify transactional boundaries, DDL, indexes, tenant-scoped ON CONFLICT, and safe escaping.
    assert "BEGIN;" in sql_text_1
    assert "SET standard_conforming_strings = on;" in sql_text_1
    assert "CREATE TABLE IF NOT EXISTS tenant_schema_migrations" in sql_text_1
    assert "CREATE TABLE IF NOT EXISTS incidents" in sql_text_1
    assert "CREATE TABLE IF NOT EXISTS ticket_reviews" in sql_text_1
    assert "CREATE TABLE IF NOT EXISTS review_actions" in sql_text_1
    assert "CREATE INDEX IF NOT EXISTS idx_incidents_tenant_customer" in sql_text_1
    assert "ON CONFLICT (tenant_id, ticket_id) DO UPDATE SET" in sql_text_1
    assert "ON CONFLICT (tenant_id, request_id) DO UPDATE SET" in sql_text_1
    assert "ON CONFLICT (tenant_id, version) DO UPDATE SET" in sql_text_1
    assert sql_text_1.rstrip().endswith("COMMIT;")

    # Verify quotes, backslashes, newlines, and SQLi strings are safely escaped inside string literals.
    assert "O''Brien''s" in sql_text_1
    assert "C:\\\\app\\\\pay\\n''; DROP TABLE incidents; --" in sql_text_1
    assert "🔥 café 日本語" in sql_text_1
    assert "NULL" in sql_text_1
    # Ensure no standalone injected DROP TABLE or DELETE FROM statement exists.
    for line in sql_text_1.splitlines():
        stripped = line.lstrip()
        assert not stripped.startswith("DROP TABLE")
        assert not stripped.startswith("DELETE FROM")


def test_sqlite_to_postgres_live_execution_idempotency_and_multitenant_isolation(tmp_path):
    tenant_a_id, db_a_live = _populate_real_tenant_db(
        "isoalpha",
        "ISO Alpha",
        shared_ticket_id="tkt_shared_001",
        shared_request_id="req_shared_001",
        email_domain="alpha.example",
    )
    tenant_b_id, db_b_live = _populate_real_tenant_db(
        "isobeta",
        "ISO Beta",
        shared_ticket_id="tkt_shared_001",
        shared_request_id="req_shared_001",
        email_domain="beta.example",
    )
    backup_a = _sqlite_online_backup(db_a_live, tmp_path / "backup_a.db")
    backup_b = _sqlite_online_backup(db_b_live, tmp_path / "backup_b.db")

    pg_conn = FakePostgresConnection()
    try:
        # First migration for Tenant A.
        report_a_1 = pg_mig.migrate_tenant_sqlite_to_postgres(
            backup_a,
            tenant_a_id,
            target_conn=pg_conn,
            verify=True,
        )
        assert report_a_1.executed_target is True
        assert report_a_1.verification is not None
        assert report_a_1.verification.verified is True
        assert (
            report_a_1.verification.source_manifest_sha256
            == report_a_1.verification.target_manifest_sha256
        )

        # Second idempotent run for Tenant A must produce zero duplicates and identical checksums.
        report_a_2 = pg_mig.migrate_tenant_sqlite_to_postgres(
            backup_a,
            tenant_a_id,
            target_conn=pg_conn,
            verify=True,
        )
        assert report_a_2.verification is not None
        assert report_a_2.verification.verified is True
        assert report_a_2.manifest_sha256 == report_a_1.manifest_sha256
        assert report_a_2.total_rows == report_a_1.total_rows

        # Migrate Tenant B into the SAME Postgres DB even with colliding ticket_id & request_id!
        report_b = pg_mig.migrate_tenant_sqlite_to_postgres(
            backup_b,
            tenant_b_id,
            target_conn=pg_conn,
            verify=True,
        )
        assert report_b.verification is not None
        assert report_b.verification.verified is True

        # Re-verify Tenant A AFTER Tenant B migrated -> Tenant A must be completely untouched.
        verify_a_after_b = pg_mig.migrate_tenant_sqlite_to_postgres(
            backup_a,
            tenant_a_id,
            target_conn=pg_conn,
            verify_only=True,
        )
        assert verify_a_after_b.verification is not None
        assert verify_a_after_b.verification.verified is True

        # Confirm both tenants' rows coexist independently with identical ticket_id='tkt_shared_001'.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT tenant_id, customer_email, affected_service FROM incidents "
            "WHERE ticket_id = %s ORDER BY tenant_id ASC",
            ("tkt_shared_001",),
        )
        rows = cur.fetchall()
        cur.close()
        assert len(rows) == 2
        by_tenant = {row[0]: (row[1], row[2]) for row in rows}
        assert by_tenant[tenant_a_id] == ("sarah.o'brien@alpha.example", "PaymentService-isoalpha")
        assert by_tenant[tenant_b_id] == ("sarah.o'brien@beta.example", "PaymentService-isobeta")

        # Empty tenant database migrates and verifies cleanly too.
        empty_tenant, _ = create_tenant("emptycorp", "Empty Corp")
        empty_backup = _sqlite_online_backup(
            tenant_db_path(empty_tenant.id),
            tmp_path / "backup_empty.db",
        )
        empty_report = pg_mig.migrate_tenant_sqlite_to_postgres(
            empty_backup,
            empty_tenant.id,
            target_conn=pg_conn,
            verify=True,
        )
        assert empty_report.tables["incidents"]["row_count"] == 0
        assert empty_report.tables["ticket_reviews"]["row_count"] == 0
        assert empty_report.tables["review_actions"]["row_count"] == 0
        assert empty_report.verification is not None
        assert empty_report.verification.verified is True
    finally:
        pg_conn.close()


def test_sqlite_to_postgres_verification_catches_content_and_row_count_drift(tmp_path):
    tenant_id, db_live = _populate_real_tenant_db("driftcorp", "Drift Corp")
    backup_path = _sqlite_online_backup(db_live, tmp_path / "drift.db")
    snapshot = pg_mig.extract_tenant_snapshot(backup_path, tenant_id)

    pg_conn = FakePostgresConnection()
    try:
        pg_mig.execute_postgres_migration(snapshot, target_conn=pg_conn, verify=True)

        # Simulate subtle single-character content tampering on review_actions.
        cur = pg_conn.cursor()
        cur.execute(
            "UPDATE review_actions SET content = content || '!' WHERE tenant_id = %s AND request_id = %s",
            (tenant_id, "req_001"),
        )
        cur.close()
        pg_conn.commit()

        with pytest.raises(pg_mig.MigrationVerificationError) as exc_content:
            pg_mig.verify_postgres_migration(snapshot, target_conn=pg_conn)
        assert any(m["table"] == "review_actions" for m in exc_content.value.mismatches)
        mismatch = next(m for m in exc_content.value.mismatches if m["table"] == "review_actions")
        assert mismatch["source_rows"] == mismatch["target_rows"]
        assert mismatch["source_sha256"] != mismatch["target_sha256"]

        # Simulate missing row (row-count drift) by deleting one review_action.
        cur = pg_conn.cursor()
        cur.execute(
            "DELETE FROM review_actions WHERE tenant_id = %s AND request_id = %s",
            (tenant_id, "req_001"),
        )
        cur.close()
        pg_conn.commit()

        with pytest.raises(pg_mig.MigrationVerificationError) as exc_count:
            pg_mig.verify_postgres_migration(snapshot, target_conn=pg_conn)
        mismatch_count = next(m for m in exc_count.value.mismatches if m["table"] == "review_actions")
        assert mismatch_count["source_rows"] == 2
        assert mismatch_count["target_rows"] == 1
    finally:
        pg_conn.close()


def test_sqlite_to_postgres_cli_and_error_handling(tmp_path, capsys, monkeypatch):
    tenant_id, db_live = _populate_real_tenant_db("clicorp", "CLI Corp")
    backup_path = _sqlite_online_backup(db_live, tmp_path / "cli.db")

    # CLI --dry-run succeeds with JSON output.
    exit_code = pg_mig.main(
        [
            "--source-sqlite",
            str(backup_path),
            "--tenant-id",
            tenant_id,
            "--dry-run",
        ]
    )
    assert exit_code == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["ok"] is True
    assert stdout_payload["dry_run"] is True
    assert stdout_payload["tables"]["incidents"]["row_count"] == 2

    # Missing required tenant tables fails cleanly with exit code 1.
    incomplete_db = tmp_path / "incomplete.db"
    conn = sqlite3.connect(incomplete_db)
    conn.execute("CREATE TABLE only_one (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    bad_schema_code = pg_mig.main(
        [
            "--source-sqlite",
            str(incomplete_db),
            "--tenant-id",
            tenant_id,
            "--dry-run",
        ]
    )
    assert bad_schema_code == 1
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload["ok"] is False
    assert "missing required tenant tables" in err_payload["error"]

    # Invalid tenant_id is rejected before touching DB.
    bad_tenant_code = pg_mig.main(
        [
            "--source-sqlite",
            str(backup_path),
            "--tenant-id",
            "bad:tenant*id",
            "--dry-run",
        ]
    )
    assert bad_tenant_code == 1
    capsys.readouterr()

    # NUL byte in string literal is rejected explicitly.
    with pytest.raises(ValueError, match="NUL byte"):
        pg_mig.format_pg_literal("abc\x00def")

    # Missing psycopg/psycopg2 gives clear actionable guidance.
    real_import = importlib.import_module

    def fake_import(name: str, package: str | None = None):
        if name in {"psycopg", "psycopg2"}:
            raise ImportError(f"No module named {name!r}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    with pytest.raises(RuntimeError) as exc_driver:
        pg_mig.migrate_tenant_sqlite_to_postgres(
            backup_path,
            tenant_id,
            target_dsn="postgresql://user:pass@localhost:5432/nexus",
        )
    assert "psycopg" in str(exc_driver.value)
    assert "--output-sql" in str(exc_driver.value)

    # CLI returns exit code 2 when post-migration parity verification detects drift.
    tampered_conn = FakePostgresConnection()
    snap = pg_mig.extract_tenant_snapshot(backup_path, tenant_id)
    pg_mig.execute_postgres_migration(snap, target_conn=tampered_conn, verify=True)
    cur = tampered_conn.cursor()
    cur.execute(
        "UPDATE incidents SET severity = 'tampered' WHERE tenant_id = %s AND ticket_id = %s",
        (tenant_id, "tkt_001"),
    )
    cur.close()
    tampered_conn.commit()

    monkeypatch.setattr(pg_mig, "_connect_postgres", lambda _dsn: tampered_conn)
    drift_exit = pg_mig.main(
        [
            "--source-sqlite",
            str(backup_path),
            "--tenant-id",
            tenant_id,
            "--target-dsn",
            "postgresql://fake/nexus",
            "--verify-only",
        ]
    )
    assert drift_exit == 2
    drift_err = json.loads(capsys.readouterr().err)
    assert drift_err["ok"] is False
    assert any(m["table"] == "incidents" for m in drift_err["mismatches"])
