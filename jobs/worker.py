"""In-process async worker loop for durable SQLite jobs."""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import uuid
from typing import Any, Awaitable, Callable

from api.stream import broadcast
from config import settings
from db.control import DATABASE_OPERATIONAL_ERRORS
from jobs.queue import (
    JobRecord,
    claim_next_job,
    complete_job,
    extend_lease,
    fail_job,
    get_job,
    recover_expired_leases,
    release_cancelled_job,
    ticket_from_job_payload,
)
from tenants.context import tenant_context
from tenants.secrets import redact_secret_value

logger = logging.getLogger("nexus.jobs.worker")


class JobWorker:
    """Single-process durable job runner with bounded concurrency and lease recovery."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        max_concurrency: int | None = None,
        poll_interval_seconds: float | None = None,
        lease_seconds: int | None = None,
        lease_renew_interval_seconds: float | None = None,
        backoff_base_seconds: float | None = None,
        executor: Callable[[JobRecord], Awaitable[None]] | None = None,
    ) -> None:
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._max_concurrency_override = max_concurrency
        self._poll_interval_override = poll_interval_seconds
        self._lease_seconds_override = lease_seconds
        self._lease_renew_interval_override = lease_renew_interval_seconds
        self._backoff_base_override = backoff_base_seconds
        self._executor = executor

        self._running = False
        self._in_flight = 0
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_limit: int | None = None
        self._wake_event: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None
        self._loop_task: asyncio.Task | None = None
        self._inflight_tasks: set[asyncio.Task] = set()

    def _resolved_max_concurrency(self) -> int:
        raw = (
            self._max_concurrency_override
            if self._max_concurrency_override is not None
            else settings.JOB_MAX_CONCURRENCY
        )
        return max(1, int(raw))

    def _resolved_poll_interval(self) -> float:
        raw = (
            self._poll_interval_override
            if self._poll_interval_override is not None
            else settings.JOB_POLL_INTERVAL_SECONDS
        )
        return max(0.01, float(raw))

    def _resolved_lease_seconds(self) -> int:
        raw = (
            self._lease_seconds_override
            if self._lease_seconds_override is not None
            else settings.JOB_LEASE_SECONDS
        )
        return max(1, int(raw))

    def _resolved_backoff_base(self) -> float:
        raw = (
            self._backoff_base_override
            if self._backoff_base_override is not None
            else settings.JOB_BACKOFF_BASE_SECONDS
        )
        return max(0.0, float(raw))

    def _ensure_semaphore(self) -> asyncio.Semaphore:
        limit = self._resolved_max_concurrency()
        if self._semaphore is None or self._semaphore_limit != limit:
            self._semaphore = asyncio.Semaphore(limit)
            self._semaphore_limit = limit
        return self._semaphore

    async def start(self) -> int:
        """Recover expired leases and start the background polling loop."""
        if self._running and self._loop_task is not None and not self._loop_task.done():
            return 0

        self._semaphore = None
        self._ensure_semaphore()
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()

        recovered = 0
        try:
            recovered = recover_expired_leases()
        except DATABASE_OPERATIONAL_ERRORS as exc:
            logger.warning(
                "job_worker_startup_recovery_skipped worker_id=%s error=%s",
                self.worker_id,
                type(exc).__name__,
            )

        self._running = True
        self._loop_task = asyncio.create_task(
            self._run_loop(),
            name=f"nexus-job-worker-{self.worker_id}",
        )
        logger.info(
            "job_worker_started worker_id=%s max_concurrency=%s recovered_leases=%s",
            self.worker_id,
            self._resolved_max_concurrency(),
            recovered,
        )
        return recovered

    def notify(self) -> None:
        """Wake the polling loop immediately when a new job is enqueued."""
        if self._wake_event is not None:
            self._wake_event.set()

    async def stop(self, timeout: float = 10.0) -> None:
        """Signal shutdown and drain or cancel in-flight job tasks cleanly."""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()

        loop_task = self._loop_task
        if loop_task is not None:
            try:
                await asyncio.wait_for(loop_task, timeout=min(timeout, 5.0))
            except asyncio.TimeoutError:
                loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
            except asyncio.CancelledError:
                pass

        pending = tuple(self._inflight_tasks)
        if pending:
            done, still_running = await asyncio.wait(pending, timeout=timeout)
            _ = done
            for task in still_running:
                task.cancel()
            if still_running:
                await asyncio.gather(*still_running, return_exceptions=True)

        self._inflight_tasks.clear()
        self._loop_task = None
        self._wake_event = None
        self._stop_event = None
        self._semaphore = None
        self._semaphore_limit = None
        logger.info("job_worker_stopped worker_id=%s", self.worker_id)

    def status(self) -> dict[str, Any]:
        """Return live runtime status for readiness checks."""
        is_alive = (
            self._running
            and self._loop_task is not None
            and not self._loop_task.done()
        )
        return {
            "running": is_alive,
            "worker_id": self.worker_id,
            "in_flight": self._in_flight,
            "max_concurrency": self._resolved_max_concurrency(),
        }

    async def process_one_job(
        self,
        *,
        now: datetime.datetime | None = None,
    ) -> JobRecord | None:
        """Claim and execute at most one runnable job under the concurrency semaphore."""
        semaphore = self._ensure_semaphore()
        await semaphore.acquire()
        try:
            job = claim_next_job(
                self.worker_id,
                lease_seconds=self._resolved_lease_seconds(),
                now=now,
            )
            if job is None:
                return None
            await self._execute_job(job, now=now)
            return get_job(job.id)
        finally:
            semaphore.release()

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        assert self._wake_event is not None
        semaphore = self._ensure_semaphore()

        while not self._stop_event.is_set():
            self._wake_event.clear()

            try:
                recover_expired_leases()
            except DATABASE_OPERATIONAL_ERRORS:
                pass
            except Exception as exc:
                logger.warning(
                    "job_worker_recovery_error worker_id=%s error=%s",
                    self.worker_id,
                    type(exc).__name__,
                )

            dispatched = False
            while not self._stop_event.is_set() and not semaphore.locked():
                await semaphore.acquire()
                try:
                    job = claim_next_job(
                        self.worker_id,
                        lease_seconds=self._resolved_lease_seconds(),
                    )
                except Exception as exc:
                    semaphore.release()
                    logger.warning(
                        "job_worker_claim_error worker_id=%s error=%s",
                        self.worker_id,
                        type(exc).__name__,
                    )
                    break

                if job is None:
                    semaphore.release()
                    break

                dispatched = True
                task = asyncio.create_task(
                    self._run_claimed_job(job, semaphore),
                    name=f"nexus-job-{job.id}",
                )
                self._inflight_tasks.add(task)
                task.add_done_callback(self._inflight_tasks.discard)

            if self._stop_event.is_set():
                break

            if not dispatched or semaphore.locked():
                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self._resolved_poll_interval(),
                    )
                except asyncio.TimeoutError:
                    pass

    async def _run_claimed_job(
        self,
        job: JobRecord,
        semaphore: asyncio.Semaphore,
    ) -> None:
        try:
            await self._execute_job(job)
        finally:
            semaphore.release()
            if self._wake_event is not None:
                self._wake_event.set()

    async def _default_execute_job(self, job: JobRecord) -> None:
        from api.webhook import run_pipeline

        ticket = ticket_from_job_payload(
            job.payload,
            fallback_ticket_id=job.ticket_id,
        )
        await run_pipeline(
            ticket,
            tenant_id=job.tenant_id,
            raise_on_error=True,
        )

    def _resolved_lease_renew_interval(self) -> float:
        if self._lease_renew_interval_override is not None:
            return max(0.01, float(self._lease_renew_interval_override))
        return max(0.05, self._resolved_lease_seconds() / 3.0)

    async def _lease_heartbeat(self, job: JobRecord) -> None:
        interval = self._resolved_lease_renew_interval()
        lease_seconds = self._resolved_lease_seconds()
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = extend_lease(
                    job.id,
                    self.worker_id,
                    expected_attempts=job.attempts,
                    lease_seconds=lease_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "job_lease_renew_error worker_id=%s job_id=%s attempts=%s error=%s",
                    self.worker_id,
                    job.id,
                    job.attempts,
                    type(exc).__name__,
                )
                continue

            if not renewed:
                logger.warning(
                    "job_lease_renew_lost worker_id=%s job_id=%s attempts=%s",
                    self.worker_id,
                    job.id,
                    job.attempts,
                )
                return

    async def _complete_job_with_retries(
        self,
        job: JobRecord,
        *,
        now: datetime.datetime | None = None,
    ) -> None:
        max_bookkeeping_attempts = 3
        for attempt in range(max_bookkeeping_attempts):
            try:
                complete_job(
                    job.id,
                    worker_id=self.worker_id,
                    expected_attempts=job.attempts,
                    now=now,
                )
                return
            except DATABASE_OPERATIONAL_ERRORS as exc:
                if attempt < max_bookkeeping_attempts - 1:
                    await asyncio.sleep(0.05 * (attempt + 1))
                    continue
                logger.error(
                    "job_complete_bookkeeping_failed worker_id=%s job_id=%s tenant_id=%s ticket_id=%s error=%s",
                    self.worker_id,
                    job.id,
                    job.tenant_id,
                    job.ticket_id,
                    type(exc).__name__,
                )
                return
            except Exception as exc:
                logger.error(
                    "job_complete_bookkeeping_failed worker_id=%s job_id=%s tenant_id=%s ticket_id=%s error=%s",
                    self.worker_id,
                    job.id,
                    job.tenant_id,
                    job.ticket_id,
                    type(exc).__name__,
                )
                return

    async def _execute_job(
        self,
        job: JobRecord,
        *,
        now: datetime.datetime | None = None,
    ) -> None:
        self._in_flight += 1
        heartbeat_task = asyncio.create_task(
            self._lease_heartbeat(job),
            name=f"nexus-lease-heartbeat-{job.id}",
        )
        pipeline_succeeded = False
        try:
            try:
                if self._executor is not None:
                    with tenant_context(job.tenant_id):
                        await self._executor(job)
                else:
                    await self._default_execute_job(job)
                pipeline_succeeded = True
            except asyncio.CancelledError:
                try:
                    release_cancelled_job(
                        job.id,
                        worker_id=self.worker_id,
                        expected_attempts=job.attempts,
                        now=now,
                    )
                except Exception as rel_exc:
                    logger.warning(
                        "job_cancel_release_failed worker_id=%s job_id=%s error=%s",
                        self.worker_id,
                        job.id,
                        type(rel_exc).__name__,
                    )
                raise
            except Exception as exc:
                safe_error = redact_secret_value(str(exc) or type(exc).__name__)
                if not getattr(exc, "sse_emitted", False):
                    try:
                        await broadcast(
                            {
                                "event": "error",
                                "ticket_id": job.ticket_id,
                                "message": safe_error,
                            },
                            tenant_id=job.tenant_id,
                        )
                    except Exception:
                        pass

                updated = fail_job(
                    job.id,
                    safe_error,
                    worker_id=self.worker_id,
                    expected_attempts=job.attempts,
                    backoff_base_seconds=self._resolved_backoff_base(),
                    now=now,
                )
                logger.warning(
                    "job_failed worker_id=%s job_id=%s tenant_id=%s ticket_id=%s attempts=%s/%s next_status=%s",
                    self.worker_id,
                    job.id,
                    job.tenant_id,
                    job.ticket_id,
                    updated.attempts,
                    updated.max_attempts,
                    updated.status,
                )
            finally:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)

            if pipeline_succeeded:
                await self._complete_job_with_retries(job, now=now)
                logger.info(
                    "job_completed worker_id=%s job_id=%s tenant_id=%s ticket_id=%s attempts=%s",
                    self.worker_id,
                    job.id,
                    job.tenant_id,
                    job.ticket_id,
                    job.attempts,
                )
        finally:
            self._in_flight -= 1


# Module-level default worker singleton.
job_worker = JobWorker()
