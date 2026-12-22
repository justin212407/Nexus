# 0012: Scaling path: Redis, worker, and Postgres

## Status

Accepted with deferred activation.
Keep the strict $0 single-worker SQLite deployment active by default.
Do not enable Redis, a separate worker, or Postgres in production until a measured capacity trigger is reached.

## Date

2026-12-22

## Context

The MVP uses one uvicorn worker, in-process jobs, in-process SSE (`SSE_BUS_BACKEND=memory`), and per-tenant SQLite.
This is simple, predictable, and stays at $0 recurring infrastructure cost.
It does not scale horizontally across multiple API processes, and SQLite has single-writer concurrency limits under heavy multi-tenant write volume.
To avoid scrambling during growth while preserving zero premature operational overhead, NEXUS ships opt-in scale adapters and a tested migration path that remain dormant until a concrete trigger fires.

## Decision

Keep the single-worker design (`--workers 1`, `SSE_BUS_BACKEND=memory`, per-tenant SQLite) until a measured trigger is reached.
Then scale in this order:
1. Enable the opt-in Redis pub/sub SSE event bus (`SSE_BUS_BACKEND=redis` and `REDIS_URL`) via `api/event_bus.py` so SSE events cross processes with strict per-tenant channel isolation (`nexus:sse:tenant:{tenant_id}`).
2. Move the durable job runner to a separate worker process publishing SSE lifecycle updates through the same Redis event bus.
3. Migrate tenant SQLite databases to multi-tenant PostgreSQL using `scripts/migrate_sqlite_to_postgres.py` and `docs/deploy/runbooks/postgres-migration.md`.
4. Add managed Redis or Postgres services only if the strict $0 requirement changes.

## Concrete capacity triggers

Measure capacity regularly using `scripts/load_test.py` and the monitoring checks in `docs/deploy/runbooks/operations.md`.
Only activate each scaling stage when its threshold is crossed consistently over normal traffic:

| Trigger | Quantitative threshold | Action |
|---|---|---|
| Multi-instance availability or deploy continuity | Zero-downtime blue-green deploys or > 1 API replica required | Enable `SSE_BUS_BACKEND=redis` with `REDIS_URL` and sticky routing |
| SSE fan-out saturation on one worker | > 200 concurrent active SSE connections across workspaces, or legitimate tenant SSE quota 429s under normal usage | Enable `SSE_BUS_BACKEND=redis` and add a second API instance |
| Webhook ingress latency regression | `scripts/load_test.py` p95 latency > 1000 ms or error rate > 1% at sustained > 60 webhooks/min with saturated single-worker CPU | Enable `SSE_BUS_BACKEND=redis` and scale out API workers |
| Durable job backlog saturation | `SELECT COUNT(*) FROM jobs WHERE status = 'queued'` stays > 25 for > 15 minutes, or median job queue wait > 60 seconds | Move the job runner to a separate worker process |
| SQLite write contention | Repeated `SQLITE_BUSY` or database lock errors in API logs under normal traffic | Migrate affected or all tenants to PostgreSQL via `scripts/migrate_sqlite_to_postgres.py` |
| Tenant fleet or database size limit | > 50 active tenants, any single tenant SQLite file > 2 GB, or nightly `deploy/backup.sh` run duration > 10 minutes | Execute the PostgreSQL migration runbook (`docs/deploy/runbooks/postgres-migration.md`) |

## Opt-in configuration

- Default ($0 single-worker): leave `SSE_BUS_BACKEND` unset or set `SSE_BUS_BACKEND=memory`.
- Multi-instance SSE fan-out (opt-in): install the optional `redis` client package outside the base image, set `SSE_BUS_BACKEND=redis`, and configure `REDIS_URL=redis://...`.
- Tenant isolation invariant: `RedisPubSubEventBus` validates every `tenant_id` with `tenants.slugs.validate_tenant_id`, rejects colons and Redis wildcards, and isolates traffic to `nexus:sse:tenant:{tenant_id}` while cross-checking the JSON envelope `tenant_id` against the subscribed channel.
- Startup safety: setting `SSE_BUS_BACKEND=redis` without `REDIS_URL` or without the optional `redis` package fails fast with an actionable error pointing back to this ADR.
- Postgres migration tool: `scripts/migrate_sqlite_to_postgres.py` opens each tenant SQLite database read-only, exports deterministic transactional idempotent SQL (`--output-sql`), supports live parameterized upserts (`--target-dsn`), and verifies per-table row counts plus SHA-256 content checksums (`--verify`).

## Consequences

- The MVP stays at $0 recurring cost with zero mandatory Redis or Postgres runtime dependencies.
- Both `redis` and `psycopg` remain optional so the default container image and `requirements.txt` stay minimal.
- Operators have tested, repeatable code paths ready before hitting scale limits.
- Enabling Redis or Postgres still adds backup, TLS, auth, and connection-pooling responsibilities once adopted.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Start with Redis and Postgres | More operational work and resource use at zero scale |
| Stay on one worker forever | Caps throughput and deploy resilience |
| Serverless queue and database | Conflicts with strict $0 and long-running jobs |
| Per-tenant containers | Strong isolation, high operational cost |

## Validation

- [x] Load test establishes the current capacity (`scripts/load_test.py` and `tests/test_load_harness.py`).
- [ ] Alerts detect backlog and SSE disconnects in live production (configured per `docs/deploy/runbooks/operations.md`).
- [x] A Redis and worker prototype is tested before adoption (`api/event_bus.py` cross-instance pub/sub fan-out and tenant isolation verified in `tests/test_scale_adapters.py`).
- [x] A SQLite to Postgres migration is tested on a real tenant backup (`scripts/migrate_sqlite_to_postgres.py` dry-run, SQL export, live idempotent upserts, multi-tenant isolation, and SHA-256 parity verification tested in `tests/test_scale_adapters.py`).

## Sources

- [Redis pub/sub](https://redis.io/docs/latest/develop/interact/pubsub/)
- [PostgreSQL documentation](https://www.postgresql.org/docs/)
- [SQLite appropriate uses](https://www.sqlite.org/whentouse.html)
- [NEXUS Operations Runbook](../runbooks/operations.md)
- [NEXUS Postgres Migration Runbook](../runbooks/postgres-migration.md)
