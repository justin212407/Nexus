"""Per-tenant usage quotas, plan tier limits, and rolling window enforcement."""

from __future__ import annotations

import math
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from db.control import control_database_path, get_control_session
from tenants.errors import TenantError, TenantNotFoundError
from tenants.secrets import (
    SUPPORTED_PLAN_TIERS,
    get_tenant_quota_settings,
    update_tenant_quota_settings,
)
from tenants.slugs import validate_tenant_id

DEFAULT_PLAN_TIER = "free"
DEFAULT_DAILY_WEBHOOK_LIMIT = 250
DEFAULT_MONTHLY_TICKET_LIMIT = 1000
DEFAULT_MAX_SSE_CONNECTIONS = 25

PLAN_QUOTA_DEFAULTS: dict[str, dict[str, int]] = {
    "free": {
        "daily_webhook_limit": DEFAULT_DAILY_WEBHOOK_LIMIT,
        "monthly_ticket_limit": DEFAULT_MONTHLY_TICKET_LIMIT,
        "max_sse_connections": DEFAULT_MAX_SSE_CONNECTIONS,
    },
    "pilot": {
        "daily_webhook_limit": 1000,
        "monthly_ticket_limit": 5000,
        "max_sse_connections": 50,
    },
    "pro": {
        "daily_webhook_limit": 5000,
        "monthly_ticket_limit": 25000,
        "max_sse_connections": 100,
    },
}

_DAILY_WINDOW = timedelta(hours=24)
_MONTHLY_WINDOW = timedelta(days=30)


@dataclass(frozen=True)
class TenantQuotaLimits:
    """Effective plan tier and usage limits for a single tenant."""

    plan_tier: str
    daily_webhook_limit: int
    monthly_ticket_limit: int
    max_sse_connections: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_tier": self.plan_tier,
            "daily_webhook_limit": self.daily_webhook_limit,
            "monthly_ticket_limit": self.monthly_ticket_limit,
            "max_sse_connections": self.max_sse_connections,
        }


@dataclass(frozen=True)
class QuotaRecordingResult:
    """Result of an atomic webhook/ticket quota check and recording."""

    daily_webhooks: int
    monthly_tickets: int
    event_ids: tuple[str, ...]
    limits: TenantQuotaLimits


class TenantQuotaExceededError(TenantError):
    """Raised when a tenant exceeds its configured webhook, ticket, or SSE quota."""

    def __init__(
        self,
        *,
        tenant_id: str,
        metric: str,
        limit: int,
        current: int,
        retry_after_seconds: int,
        detail: str,
    ) -> None:
        self.tenant_id = tenant_id
        self.metric = metric
        self.limit = limit
        self.current = current
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.detail = detail
        super().__init__(detail)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _utc_now(parsed)


def _compute_retry_after(
    oldest_created_at: str | None,
    *,
    window: timedelta,
    now_dt: datetime,
    fallback_seconds: int = 3600,
) -> int:
    oldest_dt = _parse_utc(oldest_created_at)
    if oldest_dt is None:
        return fallback_seconds
    expires_at = oldest_dt + window
    remaining = (expires_at - now_dt).total_seconds()
    return max(1, int(math.ceil(remaining)))


def _positive_int_or_default(value: Any, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return default


def get_tenant_quota_limits(
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> TenantQuotaLimits:
    """Resolve effective plan tier and quota limits for a tenant."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    quota_settings = get_tenant_quota_settings(validated_tenant_id, conn=conn)

    raw_tier = str(quota_settings.get("plan_tier") or DEFAULT_PLAN_TIER).strip().lower()
    plan_tier = raw_tier if raw_tier in SUPPORTED_PLAN_TIERS else DEFAULT_PLAN_TIER
    tier_defaults = PLAN_QUOTA_DEFAULTS[plan_tier]

    daily_webhook_limit = _positive_int_or_default(
        quota_settings.get("daily_webhook_limit"),
        tier_defaults["daily_webhook_limit"],
    )
    monthly_ticket_limit = _positive_int_or_default(
        quota_settings.get("monthly_ticket_limit"),
        tier_defaults["monthly_ticket_limit"],
    )
    max_sse_connections = _positive_int_or_default(
        quota_settings.get("max_sse_connections"),
        tier_defaults["max_sse_connections"],
    )

    return TenantQuotaLimits(
        plan_tier=plan_tier,
        daily_webhook_limit=daily_webhook_limit,
        monthly_ticket_limit=monthly_ticket_limit,
        max_sse_connections=max_sse_connections,
    )


def _query_window_usage(
    conn: sqlite3.Connection,
    tenant_id: str,
    metric: str,
    cutoff_str: str,
) -> tuple[int, str | None]:
    row = conn.execute(
        """SELECT COUNT(*) AS cnt, MIN(created_at) AS oldest
           FROM tenant_quota_events
           WHERE tenant_id = ? AND metric = ? AND created_at >= ?""",
        (tenant_id, metric, cutoff_str),
    ).fetchone()
    if row is None:
        return 0, None
    return int(row["cnt"]), row["oldest"]


def get_tenant_quota_usage(
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Return rolling-24h webhook and rolling-30d ticket counts for a tenant."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    now_dt = _utc_now(now)
    cutoff_24h = _format_utc(now_dt - _DAILY_WINDOW)
    cutoff_30d = _format_utc(now_dt - _MONTHLY_WINDOW)

    if conn is not None:
        daily_webhooks, _ = _query_window_usage(
            conn, validated_tenant_id, "webhook", cutoff_24h
        )
        monthly_tickets, _ = _query_window_usage(
            conn, validated_tenant_id, "ticket", cutoff_30d
        )
        return {
            "daily_webhooks": daily_webhooks,
            "monthly_tickets": monthly_tickets,
        }

    if not control_database_path().exists():
        raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")

    with get_control_session() as owned_conn:
        daily_webhooks, _ = _query_window_usage(
            owned_conn, validated_tenant_id, "webhook", cutoff_24h
        )
        monthly_tickets, _ = _query_window_usage(
            owned_conn, validated_tenant_id, "ticket", cutoff_30d
        )
        return {
            "daily_webhooks": daily_webhooks,
            "monthly_tickets": monthly_tickets,
        }


def check_and_record_webhook_quota(
    tenant_id: str,
    ticket_id: str,
    *,
    now: datetime | None = None,
) -> QuotaRecordingResult:
    """Atomically enforce rolling 24h webhook & 30d ticket limits and record usage events."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    cutoff_24h = _format_utc(now_dt - _DAILY_WINDOW)
    cutoff_30d = _format_utc(now_dt - _MONTHLY_WINDOW)

    with get_control_session(immediate=True) as conn:
        limits = get_tenant_quota_limits(validated_tenant_id, conn=conn)

        daily_webhooks, oldest_webhook = _query_window_usage(
            conn, validated_tenant_id, "webhook", cutoff_24h
        )
        if daily_webhooks >= limits.daily_webhook_limit:
            retry_after = _compute_retry_after(
                oldest_webhook,
                window=_DAILY_WINDOW,
                now_dt=now_dt,
            )
            raise TenantQuotaExceededError(
                tenant_id=validated_tenant_id,
                metric="webhook",
                limit=limits.daily_webhook_limit,
                current=daily_webhooks,
                retry_after_seconds=retry_after,
                detail=(
                    f"Daily webhook quota exceeded ({daily_webhooks}/"
                    f"{limits.daily_webhook_limit} in the last 24 hours)"
                ),
            )

        monthly_tickets, oldest_ticket = _query_window_usage(
            conn, validated_tenant_id, "ticket", cutoff_30d
        )
        if monthly_tickets >= limits.monthly_ticket_limit:
            retry_after = _compute_retry_after(
                oldest_ticket,
                window=_MONTHLY_WINDOW,
                now_dt=now_dt,
            )
            raise TenantQuotaExceededError(
                tenant_id=validated_tenant_id,
                metric="ticket",
                limit=limits.monthly_ticket_limit,
                current=monthly_tickets,
                retry_after_seconds=retry_after,
                detail=(
                    f"Monthly ticket quota exceeded ({monthly_tickets}/"
                    f"{limits.monthly_ticket_limit} in the last 30 days)"
                ),
            )

        webhook_event_id = f"qe_{uuid.uuid4().hex[:16]}"
        ticket_event_id = f"qe_{uuid.uuid4().hex[:16]}"
        conn.executemany(
            """INSERT INTO tenant_quota_events
               (id, tenant_id, metric, reference_id, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (webhook_event_id, validated_tenant_id, "webhook", ticket_id, now_str),
                (ticket_event_id, validated_tenant_id, "ticket", ticket_id, now_str),
            ],
        )

    return QuotaRecordingResult(
        daily_webhooks=daily_webhooks + 1,
        monthly_tickets=monthly_tickets + 1,
        event_ids=(webhook_event_id, ticket_event_id),
        limits=limits,
    )


def rollback_quota_events(event_ids: tuple[str, ...] | list[str]) -> None:
    """Remove recorded quota events when a concurrent duplicate job race occurs."""
    cleaned = [eid for eid in event_ids if isinstance(eid, str) and eid]
    if not cleaned or not control_database_path().exists():
        return
    placeholders = ",".join("?" for _ in cleaned)
    with get_control_session(immediate=True) as conn:
        conn.execute(
            f"DELETE FROM tenant_quota_events WHERE id IN ({placeholders})",
            tuple(cleaned),
        )


__all__ = [
    "DEFAULT_DAILY_WEBHOOK_LIMIT",
    "DEFAULT_MAX_SSE_CONNECTIONS",
    "DEFAULT_MONTHLY_TICKET_LIMIT",
    "DEFAULT_PLAN_TIER",
    "PLAN_QUOTA_DEFAULTS",
    "QuotaRecordingResult",
    "TenantQuotaExceededError",
    "TenantQuotaLimits",
    "check_and_record_webhook_quota",
    "get_tenant_quota_limits",
    "get_tenant_quota_settings",
    "get_tenant_quota_usage",
    "rollback_quota_events",
    "update_tenant_quota_settings",
]
