"""Durable SQLite job queue backed by the control database `jobs` table.

Implements ADR 0008: race-safe BEGIN IMMEDIATE claims with lease timeouts,
exponential backoff retries up to max_attempts, expired-lease recovery on
startup, and atomic UNIQUE(tenant_id, ticket_id) deduplication.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from config import settings
from db.control import control_database_path, get_control_session
from models.ticket import TicketContext
from tenants.errors import TenantNotFoundError, TenantStatusError
from tenants.secrets import redact_secret_value
from tenants.service import USABLE_TENANT_STATUSES
from tenants.slugs import validate_tenant_id

_MAX_ERROR_LENGTH = 1000


@dataclass(frozen=True)
class JobRecord:
    """Immutable snapshot of a row in the control DB `jobs` table."""

    id: str
    tenant_id: str
    ticket_id: str
    status: str
    attempts: int
    max_attempts: int
    payload_json: str
    lease_owner: str | None
    lease_expires_at: str | None
    next_run_at: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    completed_at: str | None

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.payload_json)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def _format_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    keys = row.keys()
    return JobRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        ticket_id=row["ticket_id"],
        status=row["status"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        payload_json=row["payload_json"],
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        next_run_at=row["next_run_at"] if "next_run_at" in keys else None,
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
    )


def _sanitize_error(error_message: str | None, *extra_secrets: str | None) -> str:
    raw = (error_message or "").strip() or "Job execution failed"
    redacted = redact_secret_value(raw, *extra_secrets)
    if len(redacted) > _MAX_ERROR_LENGTH:
        return redacted[: _MAX_ERROR_LENGTH - 3] + "..."
    return redacted


def _serialize_payload(payload: dict[str, Any] | str) -> str:
    if isinstance(payload, str):
        # Validate JSON structure before persisting.
        parsed = json.loads(payload)
        return json.dumps(parsed, sort_keys=True)
    if isinstance(payload, dict):
        return json.dumps(payload, sort_keys=True)
    raise TypeError("Job payload must be a dict or JSON string")


def ticket_to_job_payload(ticket: TicketContext) -> dict[str, Any]:
    """Serialize a TicketContext dataclass into a JSON-safe job payload dict."""
    return {
        "ticket_id": str(ticket.ticket_id),
        "customer_email": str(ticket.customer_email),
        "message_body": str(ticket.message_body),
        "created_at": ticket.created_at.isoformat(),
        "priority": ticket.priority,
        "tags": list(ticket.tags),
    }


def ticket_from_job_payload(
    payload: dict[str, Any],
    *,
    fallback_ticket_id: str | None = None,
) -> TicketContext:
    """Reconstruct a TicketContext from either serialized TicketContext or raw Intercom JSON."""
    if (
        isinstance(payload, dict)
        and "customer_email" in payload
        and "message_body" in payload
    ):
        raw_created = payload["created_at"]
        created_at = (
            raw_created
            if isinstance(raw_created, datetime.datetime)
            else datetime.datetime.fromisoformat(str(raw_created))
        )
        raw_tags = payload.get("tags") or []
        return TicketContext(
            ticket_id=str(payload.get("ticket_id") or fallback_ticket_id or ""),
            customer_email=str(payload["customer_email"]),
            message_body=str(payload["message_body"]),
            created_at=created_at,
            priority=payload.get("priority", "normal"),
            tags=[str(tag) for tag in raw_tags],
        )

    if isinstance(payload, dict) and "data" in payload:
        item = payload["data"]["item"]
        return TicketContext(
            ticket_id=str(item.get("id") or fallback_ticket_id),
            customer_email=item["user"]["email"],
            message_body=item["conversation_message"]["body"],
            created_at=datetime.datetime.fromisoformat(item["created_at"]),
            priority=item.get("priority", "normal"),
            tags=[
                tag["name"]
                for tag in (item.get("tags") or {}).get("tags", [])
            ],
        )

    raise ValueError("Unsupported job payload format")


def enqueue_job(
    tenant_id: str,
    ticket_id: str,
    payload: dict[str, Any] | str,
    *,
    max_attempts: int | None = None,
    now: datetime.datetime | None = None,
) -> tuple[JobRecord, bool]:
    """Atomically enqueue a durable job with UNIQUE(tenant_id, ticket_id) deduplication.

    Returns ``(job_record, created)``. If a job already exists for
    ``(tenant_id, ticket_id)``, returns the existing job and ``False`` without
    creating a duplicate.
    """
    validated_tenant_id = validate_tenant_id(tenant_id)
    cleaned_ticket_id = str(ticket_id or "").strip()
    if not cleaned_ticket_id:
        raise ValueError("ticket_id must not be empty")

    effective_max_attempts = max(
        1,
        int(max_attempts if max_attempts is not None else settings.JOB_MAX_ATTEMPTS),
    )
    payload_json = _serialize_payload(payload)
    now_str = _format_utc(_utc_now(now))
    job_id = f"job_{uuid.uuid4().hex[:16]}"

    with get_control_session(immediate=True) as conn:
        tenant_row = conn.execute(
            "SELECT status FROM tenants WHERE id = ?",
            (validated_tenant_id,),
        ).fetchone()
        if tenant_row is None or tenant_row["status"] == "deleted":
            raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")
        if tenant_row["status"] not in USABLE_TENANT_STATUSES:
            raise TenantStatusError(
                f"Tenant '{validated_tenant_id}' is not usable (status={tenant_row['status']})"
            )

        cursor = conn.execute(
            """INSERT OR IGNORE INTO jobs (
                   id,
                   tenant_id,
                   ticket_id,
                   status,
                   attempts,
                   max_attempts,
                   payload_json,
                   next_run_at,
                   created_at,
                   updated_at
               ) VALUES (?, ?, ?, 'queued', 0, ?, ?, ?, ?, ?)""",
            (
                job_id,
                validated_tenant_id,
                cleaned_ticket_id,
                effective_max_attempts,
                payload_json,
                now_str,
                now_str,
                now_str,
            ),
        )
        created = cursor.rowcount > 0

        row = conn.execute(
            "SELECT * FROM jobs WHERE tenant_id = ? AND ticket_id = ?",
            (validated_tenant_id, cleaned_ticket_id),
        ).fetchone()
        if row is None:  # pragma: no cover - defensive guard
            raise RuntimeError(
                f"Failed to read enqueued job for ({validated_tenant_id}, {cleaned_ticket_id})"
            )
        return _row_to_job(row), created


def claim_next_job(
    worker_id: str,
    *,
    lease_seconds: int | None = None,
    now: datetime.datetime | None = None,
) -> JobRecord | None:
    """Atomically claim the oldest runnable job using a BEGIN IMMEDIATE lease."""
    cleaned_worker_id = str(worker_id or "").strip()
    if not cleaned_worker_id:
        raise ValueError("worker_id must not be empty")

    if not control_database_path().exists():
        return None

    effective_lease = max(
        1,
        int(lease_seconds if lease_seconds is not None else settings.JOB_LEASE_SECONDS),
    )
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    lease_expires_str = _format_utc(
        now_dt + datetime.timedelta(seconds=effective_lease)
    )

    with get_control_session(immediate=True) as conn:
        candidate = conn.execute(
            """SELECT j.id
               FROM jobs j
               JOIN tenants t ON t.id = j.tenant_id
               WHERE j.status = 'queued'
                 AND t.status IN ('pending', 'active')
                 AND (j.next_run_at IS NULL OR j.next_run_at <= ?)
               ORDER BY COALESCE(j.next_run_at, j.created_at) ASC, j.created_at ASC
               LIMIT 1""",
            (now_str,),
        ).fetchone()
        if candidate is None:
            return None

        cursor = conn.execute(
            """UPDATE jobs
               SET status = 'running',
                   attempts = attempts + 1,
                   lease_owner = ?,
                   lease_expires_at = ?,
                   updated_at = ?
               WHERE id = ? AND status = 'queued'""",
            (cleaned_worker_id, lease_expires_str, now_str, candidate["id"]),
        )
        if cursor.rowcount == 0:
            return None

        row = conn.execute(
            "SELECT * FROM jobs WHERE id = ?",
            (candidate["id"],),
        ).fetchone()
        return _row_to_job(row) if row is not None else None


def extend_lease(
    job_id: str,
    worker_id: str,
    *,
    expected_attempts: int | None = None,
    lease_seconds: int | None = None,
    now: datetime.datetime | None = None,
) -> bool:
    """Extend the lease for a currently running job owned by ``worker_id``.

    When ``expected_attempts`` is supplied, fences the update to that exact
    attempt generation so a stale run cannot extend a reclaimed lease.
    """
    if not control_database_path().exists():
        return False

    effective_lease = max(
        1,
        int(lease_seconds if lease_seconds is not None else settings.JOB_LEASE_SECONDS),
    )
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    lease_expires_str = _format_utc(
        now_dt + datetime.timedelta(seconds=effective_lease)
    )

    where_clauses = ["id = ?", "status = 'running'", "lease_owner = ?"]
    params: list[Any] = [lease_expires_str, now_str, job_id, worker_id]
    if expected_attempts is not None:
        where_clauses.append("attempts = ?")
        params.append(int(expected_attempts))

    with get_control_session(immediate=True) as conn:
        cursor = conn.execute(
            f"""UPDATE jobs
                SET lease_expires_at = ?,
                    updated_at = ?
                WHERE {' AND '.join(where_clauses)}""",
            tuple(params),
        )
        return cursor.rowcount > 0


def release_cancelled_job(
    job_id: str,
    *,
    worker_id: str,
    expected_attempts: int,
    now: datetime.datetime | None = None,
) -> bool:
    """Immediately release a running job's lease on graceful worker shutdown.

    Fenced on ``(status='running', lease_owner=worker_id, attempts=expected_attempts)``
    and restores ``attempts`` by 1 (clamped at 0) so shutdown cancellation does not
    consume a retry attempt or wait for lease expiry.
    """
    if not control_database_path().exists():
        return False

    now_str = _format_utc(_utc_now(now))
    with get_control_session(immediate=True) as conn:
        cursor = conn.execute(
            """UPDATE jobs
               SET status = 'queued',
                   attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   next_run_at = ?,
                   last_error = 'Cancelled during worker shutdown',
                   updated_at = ?
               WHERE id = ?
                 AND status = 'running'
                 AND lease_owner = ?
                 AND attempts = ?""",
            (now_str, now_str, job_id, worker_id, int(expected_attempts)),
        )
        return cursor.rowcount > 0


def recover_expired_leases(*, now: datetime.datetime | None = None) -> int:
    """Recover jobs whose lease expired (e.g. after a process crash or restart).

    - Jobs with ``attempts < max_attempts`` are requeued immediately.
    - Jobs with ``attempts >= max_attempts`` are transitioned to ``failed``.

    Returns the total number of recovered jobs.
    """
    if not control_database_path().exists():
        return 0

    now_str = _format_utc(_utc_now(now))

    with get_control_session(immediate=True) as conn:
        requeued = conn.execute(
            """UPDATE jobs
               SET status = 'queued',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   next_run_at = ?,
                   last_error = 'Recovered after expired lease',
                   updated_at = ?
               WHERE status = 'running'
                 AND lease_expires_at IS NOT NULL
                 AND lease_expires_at <= ?
                 AND attempts < max_attempts""",
            (now_str, now_str, now_str),
        ).rowcount

        exhausted = conn.execute(
            """UPDATE jobs
               SET status = 'failed',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   next_run_at = NULL,
                   last_error = COALESCE(
                       NULLIF(last_error, ''),
                       'Exceeded max attempts after lease expiry'
                   ),
                   updated_at = ?
               WHERE status = 'running'
                 AND lease_expires_at IS NOT NULL
                 AND lease_expires_at <= ?
                 AND attempts >= max_attempts""",
            (now_str, now_str),
        ).rowcount

        return int(requeued) + int(exhausted)


def complete_job(
    job_id: str,
    *,
    worker_id: str | None = None,
    expected_attempts: int | None = None,
    now: datetime.datetime | None = None,
) -> JobRecord | None:
    """Mark a job completed and clear its active lease.

    When ``worker_id`` or ``expected_attempts`` is supplied, the update is strictly
    fenced to ``status = 'running'`` and matching owner/attempt generation so stale
    attempts cannot overwrite a newer claim or completion.
    """
    now_str = _format_utc(_utc_now(now))
    where_clauses = ["id = ?"]
    params: list[Any] = [now_str, now_str, job_id]
    if worker_id is not None or expected_attempts is not None:
        where_clauses.append("status = 'running'")
    if worker_id is not None:
        where_clauses.append("lease_owner = ?")
        params.append(worker_id)
    if expected_attempts is not None:
        where_clauses.append("attempts = ?")
        params.append(int(expected_attempts))

    with get_control_session(immediate=True) as conn:
        conn.execute(
            f"""UPDATE jobs
                SET status = 'completed',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    next_run_at = NULL,
                    last_error = NULL,
                    completed_at = ?,
                    updated_at = ?
                WHERE {' AND '.join(where_clauses)}""",
            tuple(params),
        )
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None


def fail_job(
    job_id: str,
    error_message: str,
    *,
    worker_id: str | None = None,
    expected_attempts: int | None = None,
    backoff_base_seconds: float | None = None,
    extra_secrets: tuple[str, ...] = (),
    now: datetime.datetime | None = None,
) -> JobRecord:
    """Record a redacted job failure and either schedule exponential backoff or fail permanently.

    When ``worker_id`` or ``expected_attempts`` is supplied, the update is strictly
    fenced to ``status = 'running'`` and matching owner/attempt generation so stale
    attempts leave the current row untouched.
    """
    safe_error = _sanitize_error(error_message, *extra_secrets)
    base = max(
        0.0,
        float(
            backoff_base_seconds
            if backoff_base_seconds is not None
            else settings.JOB_BACKOFF_BASE_SECONDS
        ),
    )
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)

    with get_control_session(immediate=True) as conn:
        existing = conn.execute(
            "SELECT * FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if existing is None:
            raise KeyError(f"Job not found: {job_id}")

        fenced = worker_id is not None or expected_attempts is not None
        if fenced:
            if existing["status"] != "running":
                return _row_to_job(existing)
            if worker_id is not None and existing["lease_owner"] != worker_id:
                return _row_to_job(existing)
            if (
                expected_attempts is not None
                and int(existing["attempts"]) != int(expected_attempts)
            ):
                return _row_to_job(existing)

        attempts = int(existing["attempts"])
        max_attempts = int(existing["max_attempts"])

        where_clauses = ["id = ?"]
        where_params: list[Any] = [job_id]
        if fenced:
            where_clauses.append("status = 'running'")
            if worker_id is not None:
                where_clauses.append("lease_owner = ?")
                where_params.append(worker_id)
            if expected_attempts is not None:
                where_clauses.append("attempts = ?")
                where_params.append(int(expected_attempts))

        where_sql = " AND ".join(where_clauses)

        if attempts < max_attempts:
            delay_seconds = base * (2 ** max(0, attempts - 1))
            next_run_str = _format_utc(
                now_dt + datetime.timedelta(seconds=delay_seconds)
            )
            conn.execute(
                f"""UPDATE jobs
                    SET status = 'queued',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        next_run_at = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE {where_sql}""",
                (next_run_str, safe_error, now_str, *where_params),
            )
        else:
            conn.execute(
                f"""UPDATE jobs
                    SET status = 'failed',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        next_run_at = NULL,
                        last_error = ?,
                        updated_at = ?
                    WHERE {where_sql}""",
                (safe_error, now_str, *where_params),
            )

        updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        assert updated is not None
        return _row_to_job(updated)


def get_job(job_id: str) -> JobRecord | None:
    """Fetch a single job by ID."""
    if not control_database_path().exists():
        return None
    with get_control_session() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None


def get_job_by_ticket(tenant_id: str, ticket_id: str) -> JobRecord | None:
    """Fetch a single job by ``(tenant_id, ticket_id)``."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    if not control_database_path().exists():
        return None
    with get_control_session() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE tenant_id = ? AND ticket_id = ?",
            (validated_tenant_id, ticket_id),
        ).fetchone()
        return _row_to_job(row) if row is not None else None


def list_jobs(
    *,
    tenant_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[JobRecord]:
    """List jobs with optional tenant and status filters, ordered oldest first."""
    if not control_database_path().exists():
        return []

    clauses: list[str] = []
    params: list[Any] = []
    if tenant_id is not None:
        clauses.append("tenant_id = ?")
        params.append(validate_tenant_id(tenant_id))
    if status is not None:
        clauses.append("status = ?")
        params.append(status)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))

    with get_control_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM jobs {where_sql} ORDER BY created_at ASC LIMIT ?",
            tuple(params),
        ).fetchall()
    return [_row_to_job(row) for row in rows]
