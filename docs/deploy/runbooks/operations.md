# NEXUS Operations and Launch Readiness Runbook

This runbook defines recovery objectives, backup and restore drills, routine deployment procedures, incident triage steps, zero-cost monitoring, and pre-pilot launch gates for NEXUS on Oracle Cloud Always Free.
It complements [deployment.md](deployment.md), [security-baseline.md](security-baseline.md), [ADR 0009](../decisions/0009-backups-and-recovery.md), and [ADR 0011](../decisions/0011-observability-and-operations.md).

## 1. Recovery objectives (RPO and RTO)

NEXUS runs as a single-node deployment on Oracle Cloud Always Free with SQLite in WAL mode and nightly encrypted backups to Cloudflare R2.
Operators and pilot companies should plan around the following recovery targets:

| Objective | Target | Mechanism |
|---|---|---|
| Recovery Point Objective (RPO) | <= 24 hours | Nightly online SQLite `.backup` snapshots run at `03:15 UTC` via `nexus-backup.timer` and `deploy/backup.sh`, retaining 7 daily and 4 weekly encrypted archives in Cloudflare R2. |
| Recovery Time Objective (RTO) | <= 60 minutes | Rebuilding a replacement Oracle ARM64 VM with `deploy/oracle/bootstrap.sh`, restoring offline `master.key` and `backup.key`, restoring `/data` from R2, starting `nexus.service`, and updating DNS `A` records. |

Single-node free-tier hosting does not provide continuous point-in-time recovery or automatic multi-VM failover.
Copy `/etc/nexus/secrets/master.key` and `/etc/nexus/secrets/backup.key` to an offline password manager outside the Oracle VM and outside the Cloudflare R2 bucket before inviting any pilot tenant.

## 2. R2 backup and restore drill procedure

Run a full backup and restore drill before pilot launch, after every database schema migration, and at least once per month during active operation.
Never restore directly into the live `/data` directory while `nexus.service` is serving traffic.

### Step 1: Trigger and verify an encrypted R2 backup

Run the backup Compose profile manually on the Oracle VM:

```bash
cd /opt/nexus
docker compose --profile backup run --rm backup
```

Confirm the command logs `PRAGMA quick_check` passing for `control.db` and every tenant database, writes `SHA256SUMS` and `manifest.json`, uploads a `.tar.gz.enc` archive to Cloudflare R2 under `daily/`, and pings `BACKUP_HEARTBEAT_URL`.
Verify that the archive is encrypted and cannot be extracted without `backup.key`:

```bash
LATEST_ARCHIVE="$(ls -1 /data/backups/daily/nexus-backup-daily-*.tar.gz.enc | tail -n 1)"
tar -tzf "$LATEST_ARCHIVE" 2>&1 || echo "Confirmed: encrypted archive is not readable as plaintext tar.gz"
```

### Step 2: Download from R2 and restore into a fresh environment

Download the latest encrypted archive directly from Cloudflare R2 into a clean scratch directory so the drill verifies remote retrieval rather than only local disk copies:

```bash
mkdir -p /tmp/nexus-r2-download
docker compose --profile backup run --rm --entrypoint sh backup -c '
  export RCLONE_CONFIG_R2_TYPE=s3
  export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
  export RCLONE_CONFIG_R2_ENDPOINT="$R2_ENDPOINT"
  export RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
  export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
  latest="$(rclone lsf --files-only "r2:${R2_BUCKET}/daily" | grep -E "\.tar\.gz\.enc$" | LC_ALL=C sort | tail -n 1)"
  rclone copyto "r2:${R2_BUCKET}/daily/${latest}" "/data/backups/drill-${latest}"
  echo "Downloaded /data/backups/drill-${latest}"
'
```

Run the verified restore script into an isolated directory:

```bash
DRILL_ARCHIVE="$(ls -1 /data/backups/drill-*.tar.gz.enc | tail -n 1)"
rm -rf /tmp/nexus-restore-drill
BACKUP_KEY_FILE=/etc/nexus/secrets/backup.key \
  bash /opt/nexus/deploy/backup.sh restore "$DRILL_ARCHIVE" /tmp/nexus-restore-drill
```

Confirm the script output reports `SHA256SUMS` verification succeeded and `PRAGMA quick_check` returned `ok` for `control/` and every restored tenant database under `tenants/`.
Inspect the restored `manifest.json` and confirm expected tenant count and schema tables exist:

```bash
cat /tmp/nexus-restore-drill/manifest.json
sqlite3 /tmp/nexus-restore-drill/control/control.db "SELECT id, slug, status FROM tenants;"
```

### Step 3: Run post-restore tenant isolation verification

Run the tenant isolation test suite against a temporary copy of the restored directory (or inside the project virtual environment) to confirm schema compatibility and tenant boundary integrity after restore:

```bash
cd /opt/nexus
cp -a /tmp/nexus-restore-drill /tmp/nexus-restore-test
CONTROL_DATABASE_URL="sqlite:////tmp/nexus-restore-test/control/control.db" \
  TENANTS_DATA_DIR="/tmp/nexus-restore-test/tenants" \
  .venv/bin/python -m pytest -q tests/test_tenant_isolation.py
```

Verify every test passes with zero failures, then remove all temporary drill files:

```bash
rm -rf /tmp/nexus-restore-drill /tmp/nexus-restore-test /tmp/nexus-r2-download "$DRILL_ARCHIVE"
```

### Step 4: Full disaster recovery on a replacement Oracle VM

If the primary Oracle VM is lost, follow this sequence to meet the <= 60 minute RTO target:

1. Provision a replacement Oracle Cloud Always Free Ampere A1 VM (Ubuntu 24.04) and attach a persistent block volume.
2. Open TCP `22`, TCP `80`, TCP `443`, and UDP `443` in the VCN Security List and remove any conflicting stock `iptables` `REJECT` rule above UFW chains.
3. Clone the repository and run `sudo BLOCK_DEVICE=/dev/oracleoci/oraclevdb bash deploy/oracle/bootstrap.sh`.
4. Copy the offline backups of `master.key` and `backup.key` into `/etc/nexus/secrets/` with permissions `0600` owned by `nexus:nexus`.
5. Restore `/opt/nexus/.env` (`0600`), download the latest `.tar.gz.enc` archive from Cloudflare R2, and run `deploy/backup.sh restore` into `/tmp/nexus-restore`.
6. Stop `nexus.service` if running, copy `/tmp/nexus-restore/control/` to `/data/control/` and `/tmp/nexus-restore/tenants/` to `/data/tenants/`, run `sudo chown -R nexus:nexus /data`, and delete `/tmp/nexus-restore`.
7. Build images with `sudo -u nexus bash -c 'cd /opt/nexus && docker compose build'`, start `sudo systemctl start nexus.service`, and verify `/health` and `/ready` return HTTP 200.
8. Update the apex and wildcard DNS `A` records in Cloudflare to the replacement VM IP and confirm HTTPS certificates issue cleanly.

## 3. Service restart, graceful deploy, and idempotent migrations

NEXUS runs strictly one uvicorn worker (`--workers 1`) as defined in ADR 0008.
Browser clients connected to `/stream` automatically reconnect after a short API restart without losing saved ticket history.

### Routine restart

```bash
sudo systemctl restart nexus.service
sudo systemctl status nexus.service
cd /opt/nexus && docker compose ps
```

### Graceful deploy with idempotent migrations

Before deploying a schema change, trigger a manual backup (`docker compose --profile backup run --rm backup`) so a fresh restore point exists.
Then pull `main`, rebuild containers, execute idempotent database migrations, and restart the stack:

```bash
cd /opt/nexus
git fetch origin main
git pull --ff-only origin main
docker compose build
docker compose run --rm api python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('db.migrations') else 1)" \
  && docker compose run --rm api python -m db.migrations
docker compose up -d --remove-orphans
```

Verify both local and public health checks immediately after restart:

```bash
curl -fsS http://127.0.0.1:8080/health || docker compose exec -T api curl -fsS http://127.0.0.1:8000/health
docker compose exec -T api curl -fsS http://127.0.0.1:8000/ready
docker compose logs --tail=50 api caddy
```

### Fast rollback

If a release degrades `/ready` or causes elevated errors, revert to the previous known-good commit and re-deploy:

```bash
cd /opt/nexus
git log -n 5 --oneline
git checkout <previous-good-sha>
docker compose build
docker compose up -d --remove-orphans
```

If a migration changed table structure incompatibly, restore the pre-deploy backup archive from `/data/backups/daily/` before restarting `nexus.service`.

## 4. Certificate failure triage

Caddy manages HTTPS certificates automatically using `tls { on_demand }` gated by `http://api:8000/internal/caddy/allow`.
When a workspace hostname or custom domain fails TLS issuance or renewal, work through the following checks in order:

1. Inspect Caddy logs for the exact ACME or `ask` error:

```bash
cd /opt/nexus
docker compose logs --tail=200 caddy
```

2. Verify the internal host allow endpoint responds with HTTP 200 for the affected hostname:

```bash
docker compose exec -T caddy wget -S -O- "http://api:8000/internal/caddy/allow?domain=<hostname>"
```

If `/internal/caddy/allow` returns HTTP 403 or 404, confirm the tenant status is `active` (not suspended or pending) and, for custom domains, verify that TXT ownership verification has completed.
Also confirm that `https://<BASE_DOMAIN>/internal/caddy/allow` returns HTTP 404 from the public internet so the internal gate is never exposed externally.

3. Verify DNS resolution and CAA records for the affected hostname:

```bash
dig +short A <hostname>
dig +short CNAME <hostname>
dig +short CAA <hostname>
```

The `A` or `CNAME` record must resolve to the Oracle VM public IP (or Cloudflare proxy for base-domain subdomains configured in `Full (strict)` mode).
If a `CAA` record is published, confirm it authorizes `letsencrypt.org` (and `pki.goog` or `zerossl.com` if configured).

4. Verify firewall reachability for HTTP-01 and TLS-ALPN-01 challenges:

```bash
sudo ufw status
sudo iptables -L INPUT -n --line-numbers
```

Confirm ports `80/tcp` and `443/tcp` are open in both UFW and Oracle VCN Security Lists, and ensure no stock `iptables` `REJECT` rule sits above the UFW chains.

5. Check Let's Encrypt rate limits and Cloudflare proxy settings:
   Let's Encrypt enforces limits such as 50 certificates per registered domain per week and 5 failed validations per hostname per hour.
   For customer custom domains, keep Cloudflare proxy disabled (DNS-only grey cloud) unless Cloudflare for SaaS is explicitly configured.

## 5. Provider outage triage (LLM, Intercom, Sentry, GitHub)

NEXUS isolates external provider failures per tenant so an upstream outage does not crash the API worker or block operators from reading existing tickets.
Structured JSON logs automatically redact secrets and customer emails while preserving `request_id` for correlation.

### Diagnose the failing provider

1. Check `/health` and `/ready` first to separate local database or disk issues from external provider failures.
2. Search structured API logs for provider errors, timeouts, HTTP 401/403/429 responses, or specific `request_id` values:

```bash
cd /opt/nexus
docker compose logs --tail=300 api | grep -Ei "error|timeout|provider|429|401|403|job"
```

3. Inspect queued or failed durable jobs (when the durable jobs table is active in `control.db`) to see whether failures are isolated to one tenant or affecting a shared upstream provider:

```bash
sqlite3 /data/control/control.db "SELECT status, COUNT(*) FROM jobs GROUP BY status;" 2>/dev/null || true
```

### Remediate and rotate credentials

- If a single workspace reports HTTP 401 or 403 errors from Intercom, Sentry, GitHub, or its LLM provider, ask the workspace owner to rotate the key in `/settings` or `/onboarding` and run the built-in credential validation check (`/onboarding/validate/<provider>`).
- If an LLM provider experiences elevated latency or 5xx errors, the workspace owner can switch to an alternate supported model or OpenAI-compatible endpoint in `/settings` without operator intervention.
- If a workspace webhook signing secret is rotated in Intercom, update the secret in NEXUS immediately so HMAC-SHA256 verification (`X-Hub-Signature-256`) continues succeeding.
- Never paste raw tenant API keys into shell history, chat logs, or GitHub issues; verify any log excerpts are redacted before sharing.

## 6. Zero-cost monitoring and alerting setup

All monitoring stays at $0 recurring cost and avoids sending customer ticket content to third-party observability vendors.

### UptimeRobot (free tier)

Configure three monitors in UptimeRobot pointing to your production `BASE_DOMAIN`:

1. **API Liveness**: HTTPS monitor on `https://<BASE_DOMAIN>/health` every 5 minutes, alerting if HTTP status is not `200` or keyword `"ok"` is missing.
2. **API Readiness**: HTTPS monitor on `https://<BASE_DOMAIN>/ready` every 5 minutes, alerting if HTTP status is not `200` (catches SQLite failures, unwritable `/data`, or low disk space).
3. **TLS Certificate Expiry**: Enable SSL/TLS expiry monitoring (or pair with a free external certificate check) to alert when any base-domain or pilot certificate has <= 14 days remaining before expiry.

### Disk-space alert (`deploy/disk-guard.sh`)

`deploy/oracle/bootstrap.sh` installs `/usr/local/bin/nexus-disk-guard.sh` and enables `nexus-disk-guard.timer` every 15 minutes.
Configure these variables in `/opt/nexus/.env`:

```bash
DISK_ALERT_THRESHOLD_PCT=80
DISK_ALERT_WEBHOOK_URL=https://hooks.example.org/services/...
```

Verify timer execution and logs:

```bash
systemctl list-timers 'nexus-*'
journalctl -u nexus-disk-guard.service -n 20
```

Confirm `/etc/docker/daemon.json` and `docker-compose.yml` retain JSON log rotation (`max-size: 10m`, `max-file: 5`) so container logs cannot exhaust `/`.

### Backup heartbeat (`healthchecks.io` free tier)

1. Create a check in `healthchecks.io` named `nexus-nightly-backup` with a 24-hour period and a 2-hour grace time aligned to `03:15 UTC`.
2. Copy the ping URL into `/opt/nexus/.env` as `BACKUP_HEARTBEAT_URL=https://hc-ping.com/<uuid>`.
3. Run one manual backup (`docker compose --profile backup run --rm backup`) and confirm `healthchecks.io` records a successful ping.
4. Note that `deploy/backup.sh` automatically pings `${BACKUP_HEARTBEAT_URL}/fail` on non-zero exit so failed backups alert immediately instead of waiting for the grace period.

### Load-test verification (`scripts/load_test.py`)

Validate single-worker SSE fan-out and signed Intercom webhook ingress before pilot launch using the built-in async load harness:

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

For fast local or CI verification without external network traffic, run the harness in-process:

```bash
python scripts/load_test.py --in-process --sse-clients 10 --webhooks-per-minute 120 --duration-seconds 3
```

Confirm the JSON summary reports `"passed": true`, zero failed SSE connections, and webhook p95 latency within budget.

## 7. Security baseline and pre-pilot launch gate checklist

Do not enable public self-serve signup until every repository, live-host, legal, and pilot observation gate below is complete.

### Automated repository security checks

Run these checks locally and confirm `.github/workflows/security.yml` and `.github/workflows/ci.yml` pass on `main`:

```bash
python -m pytest -q
(cd frontend && NODE_ENV=test npm test -- --run && npm run build)
pip-audit -r requirements.txt
(cd frontend && npm audit --omit=dev)
bandit -r agents api coral db integrations models pipeline security -lll
```

Review Trivy filesystem and container image scan findings in GitHub Actions and resolve or explicitly document any accepted risk before launch.

### Live Oracle VM external verification

Complete these external checks against the live production host before onboarding pilot companies:

- [ ] **R2 backup and restore drill**: Run Section 2 end-to-end against real Cloudflare R2 and confirm `tests/test_tenant_isolation.py` passes on the restored databases.
- [ ] **TLS verification**: Run SSL Labs (`https://www.ssllabs.com/ssltest/`) against `<BASE_DOMAIN>` and a pilot tenant subdomain and confirm grade A or A+ with HSTS active.
- [ ] **Email deliverability**: Send a verification email through Brevo or Resend and verify SPF, DKIM, and DMARC pass via `mail-tester.com` (score >= 9/10).
- [ ] **OWASP ZAP baseline**: Run the OWASP ZAP baseline scan against the apex host and an authenticated pilot tenant host and triage all medium or higher findings.
- [ ] **Edge isolation check**: Confirm `https://<BASE_DOMAIN>/internal/caddy/allow` returns HTTP 404, unknown hostnames do not trigger TLS issuance, and `/docs` returns HTTP 404 in production.
- [ ] **Load check**: Run `scripts/load_test.py` at 50 concurrent SSE clients and 10 signed webhooks/min for 60 seconds with 0% errors.
- [ ] **Legal and status publication**: Confirm `/terms`, `/privacy`, `/dpa`, `/subprocessors`, `/security`, and `/status` load cleanly without login on both apex and tenant hostnames.
- [ ] **Monitoring alerts tested**: Confirm UptimeRobot (`/health`, `/ready`, TLS expiry), `nexus-disk-guard.timer`, and `healthchecks.io` backup heartbeat deliver real notifications.

### 1-week pilot observation gate

Before opening public self-serve signup (`SIGNUP_ENABLED=true`):

1. Keep `SIGNUP_ENABLED=false` initially and invite 1 to 3 pilot companies directly.
2. Observe production for 7 consecutive days across live tickets, operator replies, and nightly backups.
3. Require all of the following exit criteria before enabling public self-serve signup:
   - 7 consecutive successful nightly R2 backups with green `healthchecks.io` heartbeats.
   - Zero cross-tenant data leakage, authentication bypass, or secret-redaction incidents.
   - Zero unhandled single-worker crashes or out-of-memory restarts in `docker compose logs`.
   - Root (`/`) and data (`/data`) disk utilization steady well below the 80% alert threshold.
   - Confirmed pilot operator feedback that draft review, evidence inspection, and human-approved dispatch work reliably.
