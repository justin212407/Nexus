# 0008: One worker with durable jobs and in-process SSE

## Status

Accepted for the MVP.

## Date

2026-12-19

## Context

The current app runs the pipeline in a FastAPI `BackgroundTasks` callback.
A restart loses work.
SSE subscribers are stored in one module-global set.
Multiple workers would each have their own subscriber set, so events would not reach every browser.
The first deployment is small and must stay at $0.

## Decision

Run one uvicorn worker.
Add a durable `jobs` table in the control database.
Enqueue webhook work and return 200 immediately.
Run an in-process worker loop that claims jobs with a lease and retries failures.
Recover expired leases at startup.
Limit concurrent jobs with an `asyncio.Semaphore`.
Broadcast SSE events only to the tenant's subscribers in the same process.
Keep Redis and a separate worker out of the MVP.

## Consequences

- SSE works without a message bus.
- A restart does not silently lose queued work.
- Deploys briefly interrupt service.
- Throughput is capped by one process.
- A long provider call can still occupy resources, so concurrency must be limited.
- Horizontal scaling requires a later redesign.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Current BackgroundTasks only | Simple, but loses work and has no retry |
| Celery, RQ, or arq with Redis | Durable and scalable, but more services and operations |
| Separate worker plus Redis pub/sub | Correct for multiple instances, but not needed for the first launch |
| Serverless queue | Fits the free constraint poorly and breaks SSE |
| Multiple uvicorn workers now | Breaks SSE isolation and needs sticky sessions |

## Validation

- [ ] A signed webhook creates one job and one brief.
- [ ] A duplicate webhook is idempotent.
- [ ] A restart during a job resumes or safely retries.
- [ ] A failed job is marked failed after the retry limit.
- [ ] An SSE client receives only its tenant's events.
- [ ] Concurrency limits prevent executor starvation.

## Scaling trigger

Move to Redis pub/sub and a separate worker when any of these occur:
- More than one app instance is needed.
- SSE clients must connect to different processes.
- Job volume consistently exceeds the single-worker capacity.
- Deploy downtime becomes unacceptable.

## Sources

- [FastAPI background tasks](https://fastapi.tiangolo.com/tutorial/background-tasks/)
- [Starlette SSE](https://www.starlette.io/responses/#streamingresponse)
- [SQLite write-ahead logging](https://www.sqlite.org/wal.html)
