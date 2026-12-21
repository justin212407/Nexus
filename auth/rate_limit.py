"""Per-IP, per-email, login lockout, and daily tenant cap controls for auth."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict, deque
from datetime import timedelta
from threading import Lock

from fastapi import HTTPException, Request

from auth.sessions import format_utc, utc_now
from config import settings
from db.control import control_database_path, get_control_session


def get_client_ip(request: Request) -> str:
    """Extract client IP address, honoring X-Forwarded-For only when trusted."""
    client = request.client
    client_ip = client.host if client and client.host else "unknown"
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            first = forwarded.split(",", 1)[0].strip()
            if first:
                return first
    return client_ip


class AuthRateLimiter:
    """In-process sliding-window limits and per-(tenant, email) login lockout."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}
        self._locked_until: dict[tuple[str, str], float] = {}
        self._lock = Lock()
        self._last_cleanup = time.monotonic()

    def allow_key(
        self,
        key: str,
        *,
        limit: int | None = None,
        window_seconds: int = 60,
    ) -> tuple[bool, int]:
        """Check and record a hit against a dynamic sliding window."""
        effective_limit = max(
            1,
            int(limit if limit is not None else settings.AUTH_RATE_LIMIT_PER_MINUTE),
        )
        effective_window = max(1, int(window_seconds))
        now = time.monotonic()
        cutoff = now - effective_window

        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= effective_limit:
                retry_after = max(1, int(effective_window - (now - hits[0])) + 1)
                return False, retry_after

            hits.append(now)
            self._cleanup(now, effective_window)
            return True, 0

    def enforce_ip_and_email(
        self,
        bucket: str,
        *,
        client_ip: str,
        email: str | None = None,
        limit: int | None = None,
        window_seconds: int = 60,
    ) -> None:
        """Enforce both per-IP and optional per-email limits for an auth action."""
        ip_allowed, ip_retry = self.allow_key(
            f"{bucket}:ip:{client_ip}",
            limit=limit,
            window_seconds=window_seconds,
        )
        if not ip_allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(ip_retry)},
            )

        if email:
            normalized = email.strip().lower()
            email_allowed, email_retry = self.allow_key(
                f"{bucket}:email:{normalized}",
                limit=limit,
                window_seconds=window_seconds,
            )
            if not email_allowed:
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests. Please try again later.",
                    headers={"Retry-After": str(email_retry)},
                )

    def check_login_lockout(self, tenant_id: str, email: str) -> tuple[bool, int]:
        """Return (is_locked, retry_after_seconds) for (tenant_id, email)."""
        key = (tenant_id, email.strip().lower())
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(key)
            if until is None:
                return False, 0
            if now >= until:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
                return False, 0
            return True, max(1, int(until - now) + 1)

    def record_login_failure(self, tenant_id: str, email: str) -> tuple[bool, int]:
        """Increment consecutive login failure count and engage lockout at threshold."""
        key = (tenant_id, email.strip().lower())
        threshold = max(1, int(settings.LOGIN_LOCKOUT_THRESHOLD))
        lockout_seconds = max(1, int(settings.LOGIN_LOCKOUT_MINUTES)) * 60
        now = time.monotonic()

        with self._lock:
            until = self._locked_until.get(key)
            if until is not None and now >= until:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)

            prev_count, prev_seen = self._failures.get(key, (0, 0.0))
            if prev_seen and (now - prev_seen) > lockout_seconds:
                prev_count = 0

            count = prev_count + 1
            self._failures[key] = (count, now)
            if count >= threshold:
                self._locked_until[key] = now + lockout_seconds
                return True, lockout_seconds
            return False, 0

    def record_login_success(self, tenant_id: str, email: str) -> None:
        """Clear consecutive failure count and lockout for (tenant_id, email)."""
        key = (tenant_id, email.strip().lower())
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def reset(self) -> None:
        """Reset all in-memory rate limits and lockout states."""
        with self._lock:
            self._hits.clear()
            self._failures.clear()
            self._locked_until.clear()

    def _cleanup(self, now: float, window_seconds: int) -> None:
        if now - self._last_cleanup < window_seconds:
            return
        self._last_cleanup = now
        cutoff = now - window_seconds
        stale = [
            key
            for key, hits in self._hits.items()
            if not hits or hits[-1] <= cutoff
        ]
        for key in stale:
            self._hits.pop(key, None)

        lockout_ttl = max(1, int(settings.LOGIN_LOCKOUT_MINUTES)) * 60
        expired_locks = [
            key for key, until in self._locked_until.items() if now >= until
        ]
        for key in expired_locks:
            self._locked_until.pop(key, None)
            self._failures.pop(key, None)

        stale_failures = [
            key
            for key, (_, last_seen) in self._failures.items()
            if (now - last_seen) > lockout_ttl and key not in self._locked_until
        ]
        for key in stale_failures:
            self._failures.pop(key, None)


auth_rate_limiter = AuthRateLimiter()


def reset_auth_rate_limits() -> None:
    """Clear auth rate-limit windows and login lockout counters."""
    auth_rate_limiter.reset()


def count_recent_tenant_signups(*, conn: sqlite3.Connection | None = None) -> int:
    """Return the number of tenants created in the control DB over the last 24 hours."""
    cutoff = format_utc(utc_now() - timedelta(hours=24))
    sql = "SELECT COUNT(*) AS total FROM tenants WHERE created_at >= ?"
    if conn is not None:
        row = conn.execute(sql, (cutoff,)).fetchone()
        return int(row["total"]) if row is not None else 0

    if not control_database_path().exists():
        return 0
    with get_control_session() as owned_conn:
        row = owned_conn.execute(sql, (cutoff,)).fetchone()
        return int(row["total"]) if row is not None else 0


def enforce_daily_tenant_signup_cap(*, conn: sqlite3.Connection | None = None) -> None:
    """Reject signup with 429 when the global 24-hour tenant creation cap is reached."""
    cap = int(settings.DAILY_TENANT_SIGNUP_CAP)
    if cap <= 0 or count_recent_tenant_signups(conn=conn) >= cap:
        raise HTTPException(
            status_code=429,
            detail="Daily workspace signup limit reached. Please try again tomorrow.",
            headers={"Retry-After": "3600"},
        )
