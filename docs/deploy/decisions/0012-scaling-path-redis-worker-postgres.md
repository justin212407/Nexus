# 0012: Scaling path: Redis, worker, and Postgres

## Status

Proposed.
Do not implement before a measured trigger.

## Date

2026-12-19

## Context

The MVP uses one uvicorn worker, in-process jobs, in-process SSE, and per-tenant SQLite.
This is simple and cheap.
It does not scale horizontally and SQLite has write-concurrency limits.

## Decision

Keep the single-worker design until a measured trigger is reached.
Then scale in this order:
1. Add Redis pub/sub so SSE events can cross processes.
2. Move the job runner to a separate worker process.
3. Move tenant data to Postgres.
4. Add managed services only if the strict $0 requirement changes.

## Triggers

| Trigger | Action |
|---|---|
| More than one app instance is needed | Redis pub/sub and sticky routing |
| SSE clients connect to different processes | Redis pub/sub |
| Job backlog consistently exceeds capacity | Separate worker and queue |
| SQLite write contention or database size becomes a limit | Postgres migration |
| More than a few dozen active tenants | Re-evaluate per-tenant SQLite operations |
| Deploy downtime becomes unacceptable | Blue-green or multi-instance rollout |

## Consequences

- The MVP avoids premature infrastructure.
- A future migration is real work and must be planned.
- Redis adds one more service to secure and back up.
- Postgres adds connection pooling, migrations, and backup procedures.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Start with Redis and Postgres | More operational work and resource use at zero scale |
| Stay on one worker forever | Caps throughput and deploy resilience |
| Serverless queue and database | Conflicts with strict $0 and long-running jobs |
| Per-tenant containers | Strong isolation, high operational cost |

## Validation

- [ ] Load test establishes the current capacity.
- [ ] Alerts detect backlog and SSE disconnects.
- [ ] A Redis and worker prototype is tested before adoption.
- [ ] A SQLite to Postgres migration is tested on a real tenant backup.

## Sources

- [Redis pub/sub](https://redis.io/docs/latest/develop/interact/pubsub/)
- [PostgreSQL documentation](https://www.postgresql.org/docs/)
- [SQLite appropriate uses](https://www.sqlite.org/whentouse.html)
