# NEXUS Scaling, Redis SSE Fan-Out, and PostgreSQL Migration Runbook

This runbook documents when to leave the $0 single-worker SQLite baseline, how to enable opt-in Redis pub/sub SSE fan-out, and how to migrate per-tenant SQLite databases to multi-tenant PostgreSQL with cryptographic parity verification.
It implements the operational procedure for [ADR 0012](../decisions/0012-scaling-path-redis-worker-postgres.md) and complements [operations.md](operations.md).

## 1. When to trigger (and when NOT to)

Do not enable Redis or migrate to PostgreSQL during early pilot traffic or while the single Oracle Always Free VM meets latency and reliability targets.
The default deployment (`--workers 1`, `SSE_BUS_BACKEND=memory`, per-tenant SQLite in WAL mode) has zero recurring infrastructure cost and zero external broker or database dependencies.

Proceed with scaling only when one or more measured triggers from ADR 0012 are observed:

1. **Redis pub/sub SSE trigger**:
   - You need more than 1 API instance for zero-downtime blue-green deploys or high availability.
   - Total concurrent active SSE connections exceed 200 across workspaces, or single-worker webhook p95 latency in `scripts/load_test.py` exceeds 1000 ms under sustained traffic (> 60 webhooks/min).
   - You are splitting the durable job runner into a separate worker process that must broadcast live SSE ticket updates to API instances.
2. **PostgreSQL migration trigger**:
   - API logs show recurring `SQLITE_BUSY` or write-lock contention errors under normal load.
   - Active tenant count exceeds 50 workspaces.
   - Any single tenant SQLite database exceeds 2 GB, or the nightly backup job (`deploy/backup.sh`) takes longer than 10 minutes to snapshot and verify all databases.

Before changing infrastructure, run the load harness against the current host to record a baseline:

```bash
python scripts/load_test.py \
  --base-url https://pilot.<BASE_DOMAIN> \
  --sse-clients 50 \
  --webhooks-per-minute 10 \
  --duration-seconds 60 \
  --webhook-secret "<tenant-webhook-secret>" \
  --session-cookie "__Secure-nexus_session=<pilot-session-token>" \
  --max-p95-ms 1000 \
  --max-error-rate 0.01
```

## 2. Enabling opt-in Redis pub/sub SSE fan-out

NEXUS defaults to `InMemoryEventBus` (`SSE_BUS_BACKEND=memory`).
Switching to `RedisPubSubEventBus` is opt-in through environment variables so single-worker installs never require Redis.

### Step 1: Provision a secured Redis instance

Bind Redis strictly to an internal Docker network or private VPC interface with authentication (`requirepass` or Redis ACLs) and TLS enabled for any non-loopback hop.
Never expose Redis port `6379` on a public interface.

### Step 2: Install the optional Python Redis client

Because `redis` is intentionally excluded from the default $0 dependency set, install it in your multi-instance image or virtual environment:

```bash
pip install "redis>=5,<6"
```

### Step 3: Configure environment variables

Set the event bus backend and Redis URL in `/opt/nexus/.env` on every API instance and worker process:

```bash
SSE_BUS_BACKEND=redis
REDIS_URL=redis://:<strong-password>@redis:6379/0
```

Each tenant is isolated to its own Redis channel named `nexus:sse:tenant:{tenant_id}`.
`api/event_bus.py` rejects any `tenant_id` containing colons, Redis glob wildcards (`*`, `?`, `[`, `]`), whitespace, or newlines, and drops any incoming pub/sub message whose JSON envelope `tenant_id` does not match the subscribed channel.

### Step 4: Verify cross-instance SSE delivery

1. Start two API instances pointing at the same `REDIS_URL`.
2. Open an authenticated `/stream` connection on Instance B for a test tenant.
3. Trigger a ticket broadcast on Instance A for the same tenant and confirm the SSE frame arrives on Instance B with matching `tenant_id`.
4. Confirm a second tenant connected to Instance B receives zero frames from the first tenant's broadcast.

To revert immediately to single-worker in-memory fan-out, set `SSE_BUS_BACKEND=memory` (or remove the variable) and restart the single API container.

## 3. Preparing a consistent SQLite tenant backup

Never point the migration tool directly at a live database file that is actively receiving writes if you want a point-in-time cutover snapshot.
Always take a consistent online SQLite backup first (or restore a verified archive from Cloudflare R2 per `docs/deploy/runbooks/operations.md`).

### Step 1: Capture an online snapshot and verify integrity

For a tenant with ID `TENANT_ID` (for example `ten_a1b2c3d4e5f60708`):

```bash
TENANT_ID="ten_a1b2c3d4e5f60708"
SNAPSHOT_DIR="/tmp/nexus-pg-migration/${TENANT_ID}"
mkdir -p "${SNAPSHOT_DIR}"

sqlite3 "/data/tenants/${TENANT_ID}/nexus.db" ".backup '${SNAPSHOT_DIR}/nexus.db'"
sqlite3 "${SNAPSHOT_DIR}/nexus.db" "PRAGMA quick_check;"
```

Confirm `PRAGMA quick_check;` prints exactly `ok`.
The migration script always opens `--source-sqlite` in read-only mode (`mode=ro` and `PRAGMA query_only = ON`) so the backup file is never mutated.

## 4. Dry-run and deterministic SQL export

Choose `--schema-mode per-tenant` when migrating a tenant into the per-tenant PostgreSQL schema runtime used by `db/session.py` (for example Neon or Render deployments).
Each tenant receives its own isolated PostgreSQL schema derived injectively by `db.postgres.postgres_tenant_schema(tenant_id)` containing `schema_migrations`, `incidents`, `ticket_reviews`, and `review_actions`.
Use the default `--schema-mode shared` only when targeting shared `tenant_id`-scoped analytical or staging tables.

Run a dry-run first to validate the source tenant schema (`schema_migrations`, `incidents`, `ticket_reviews`, `review_actions`) and capture baseline per-table row counts and SHA-256 content checksums:

```bash
python scripts/migrate_sqlite_to_postgres.py \
  --source-sqlite "${SNAPSHOT_DIR}/nexus.db" \
  --tenant-id "${TENANT_ID}" \
  --schema-mode per-tenant \
  --dry-run
```

Save the JSON output as your pre-migration parity baseline.
Next, generate a deterministic, transactional, idempotent PostgreSQL SQL script for review or offline `psql` execution:

```bash
python scripts/migrate_sqlite_to_postgres.py \
  --source-sqlite "${SNAPSHOT_DIR}/nexus.db" \
  --tenant-id "${TENANT_ID}" \
  --schema-mode per-tenant \
  --output-sql "${SNAPSHOT_DIR}/${TENANT_ID}.sql"
```

Verify the generated SQL begins with `BEGIN;`, sets `client_encoding = 'UTF8'` and `standard_conforming_strings = on`, creates the isolated tenant schema with `CREATE SCHEMA IF NOT EXISTS`, switches `SET LOCAL search_path`, creates the tenant tables and indexes with `IF NOT EXISTS`, writes idempotent `ON CONFLICT (...) DO UPDATE` statements in foreign-key order (`schema_migrations`, `incidents`, `ticket_reviews`, `review_actions`), aligns the `incidents` serial sequence, and ends with `COMMIT;`.

## 5. Executing the live migration and verifying parity

You can load the tenant into PostgreSQL either directly via `--target-dsn` (using parameterized DB-API queries) or by running the exported SQL through `psql` followed by `--verify-only`.

### Option A: Direct live execution with automatic parity check

Install the optional Postgres driver (`psycopg` v3 or `psycopg2`) in the migration environment:

```bash
pip install "psycopg[binary]>=3.2,<4"
```

Run the migration with automatic post-migration parity verification:

```bash
export POSTGRES_DSN="postgresql://nexus_migrator:<password>@<pg-host>:5432/nexus?sslmode=require"

python scripts/migrate_sqlite_to_postgres.py \
  --source-sqlite "${SNAPSHOT_DIR}/nexus.db" \
  --tenant-id "${TENANT_ID}" \
  --schema-mode per-tenant \
  --target-dsn "${POSTGRES_DSN}" \
  --verify
```

Confirm the command exits with status `0` and prints `"ok": true` along with `"verified": true` and matching `source_manifest_sha256` and `target_manifest_sha256`.

### Option B: Apply exported SQL with `psql` and verify separately

```bash
psql "${POSTGRES_DSN}" -v ON_ERROR_STOP=1 -f "${SNAPSHOT_DIR}/${TENANT_ID}.sql"

python scripts/migrate_sqlite_to_postgres.py \
  --source-sqlite "${SNAPSHOT_DIR}/nexus.db" \
  --tenant-id "${TENANT_ID}" \
  --schema-mode per-tenant \
  --target-dsn "${POSTGRES_DSN}" \
  --verify-only
```

### Confirming idempotency and multi-tenant isolation

Re-run the same migration command a second time for the same tenant and confirm exit code `0`, identical per-table row counts, and identical `manifest_sha256` with zero duplicate rows.
Because every target table is keyed by composite primary keys starting with `tenant_id` (`(tenant_id, version)`, `(tenant_id, ticket_id)`, and `(tenant_id, request_id)`), migrating multiple tenants that share overlapping `ticket_id` values (such as `tkt_001`) stores each tenant's rows independently without collision.

## 6. Parity sign-off checklist before cutover

Complete every item below for each migrated tenant before switching application traffic:

- [ ] Online SQLite backup completed and `PRAGMA quick_check` returned `ok`.
- [ ] `--dry-run` validated all four required tenant tables (`schema_migrations`, `incidents`, `ticket_reviews`, `review_actions`).
- [ ] Live migration exited `0` with `"verified": true` for all four target tables (`tenant_schema_migrations`, `incidents`, `ticket_reviews`, `review_actions`).
- [ ] `source_manifest_sha256` equals `target_manifest_sha256` and matches the `--dry-run` baseline.
- [ ] Second idempotent run succeeded with unchanged row counts and unchanged SHA-256 digests.
- [ ] Cross-tenant spot check confirmed `SELECT COUNT(*) FROM incidents WHERE tenant_id = '<TENANT_ID>'` matches the SQLite `incidents` count without altering any other tenant's counts.
- [ ] Snapshot directory `/tmp/nexus-pg-migration` was securely removed after cutover sign-off so customer ticket data is not left in `/tmp`.

## 7. Rollback procedure

Because `scripts/migrate_sqlite_to_postgres.py` opens every source SQLite file strictly read-only, the original `/data/tenants/<TENANT_ID>/nexus.db` files and Cloudflare R2 backups remain completely untouched during migration.

If post-cutover verification detects unexpected errors, latency regressions, or parity drift:

1. Stop writes on the scaled deployment or route traffic back to the single-worker SQLite stack (`--workers 1`).
2. Set `SSE_BUS_BACKEND=memory` in `/opt/nexus/.env` if Redis pub/sub was enabled as part of the same change.
3. Restart `nexus.service` and confirm `/health` and `/ready` return HTTP 200 against the untouched `/data/tenants/` SQLite files.
4. Preserve the target PostgreSQL tables for post-mortem inspection (do not `DROP` until root cause is recorded).
5. If a single tenant's Postgres rows must be purged before retrying, delete in reverse foreign-key order inside a transaction scoped strictly to `tenant_id`:

```sql
BEGIN;
DELETE FROM review_actions WHERE tenant_id = 'ten_a1b2c3d4e5f60708';
DELETE FROM ticket_reviews WHERE tenant_id = 'ten_a1b2c3d4e5f60708';
DELETE FROM incidents WHERE tenant_id = 'ten_a1b2c3d4e5f60708';
DELETE FROM tenant_schema_migrations WHERE tenant_id = 'ten_a1b2c3d4e5f60708';
COMMIT;
```

6. Re-run `scripts/migrate_sqlite_to_postgres.py --verify-only` or re-test on a staging copy before scheduling another cutover window.
