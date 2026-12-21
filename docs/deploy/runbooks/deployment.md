# NEXUS Production Deployment Runbook

This runbook documents how to build, bootstrap, run, back up, restore, and deploy NEXUS on Oracle Cloud Always Free at $0 recurring cost.
It implements the infrastructure decisions in ADR 0001, ADR 0003, ADR 0008, ADR 0009, ADR 0010, and ADR 0011.

> [!WARNING]
> Do not expose NEXUS to the public internet or configure production deploy secrets until authentication (#40), tenant isolation (#34 and #39), and per-tenant secret storage (#41) are merged.

## Architecture summary

- Edge proxy and static SPA server: Caddy 2.8 serving the Vite build from `/srv/frontend` with automatic on-demand TLS and unbuffered SSE proxying for `/stream`.
- Application server: FastAPI on Python 3.12 running strictly one uvicorn worker (`--workers 1`) as non-root user `nexus` (UID/GID `10001`), as required by ADR 0008.
- Storage: Persistent Oracle block volume mounted at `/data` containing `/data/control`, `/data/tenants`, `/data/logs`, and `/data/backups`, with host secrets at `/etc/nexus/secrets`.
- Backups: Nightly online SQLite `.backup` snapshots encrypted with AES-256-CBC (PBKDF2) and uploaded to Cloudflare R2 free tier with 7 daily and 4 weekly archives retained.

## Local Docker Compose run

Use the local override file to build the frontend, start Caddy and the API, and verify the stack over HTTP on `http://127.0.0.1:8080` without public DNS or ACME certificates.

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.local.yml up --build -d
```

Verify the local stack:

```bash
curl -fsS http://127.0.0.1:8080/health
curl -fsS http://127.0.0.1:8080/ready
curl -i http://127.0.0.1:8080/internal/caddy/allow
curl -N --max-time 5 http://127.0.0.1:8080/stream
```

`/health` and `/ready` should return HTTP 200 JSON, `/internal/caddy/allow` must return HTTP 404 at Caddy, and `/stream` should immediately emit `: connected` without buffering.
Open `http://127.0.0.1:8080/` in a browser to verify the built SPA loads from Caddy.
Stop and clean up local containers and volumes when finished:

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.local.yml down -v
```

### Validate Caddyfile changes

Run Caddy's built-in validator before pushing any edge routing change:

```bash
docker run --rm \
  -e ACME_EMAIL=ops@example.org \
  -e CADDY_TLS_ASK_URL=http://api:8000/internal/caddy/allow \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  caddy:2.8-alpine caddy validate --config /etc/caddy/Caddyfile
```

## Oracle Cloud Always Free VM bootstrap

1. Provision an Oracle Cloud Always Free Ampere A1 instance (ARM64) with Ubuntu 24.04 and attach a persistent block volume for `/data`.
2. In the Oracle Cloud VCN Security List (or NSG), allow inbound TCP `22` (ideally restricted to your IP), TCP `80`, TCP `443`, and UDP `443`.
3. Note that Oracle's stock Ubuntu images ship with restrictive `iptables` rules alongside UFW.
   If HTTP/HTTPS traffic is blocked even after UFW is enabled, inspect `sudo iptables -L INPUT -n --line-numbers` and remove the default `REJECT` rule above UFW chains (then save with `netfilter-persistent save` if installed).
4. Run the idempotent bootstrap script as root, passing `BLOCK_DEVICE` if you attached an Oracle block volume:

```bash
sudo BLOCK_DEVICE=/dev/oracleoci/oraclevdb bash deploy/oracle/bootstrap.sh
```

The bootstrap script performs the following steps safely and idempotently:

- Creates non-root deploy user `nexus` (UID/GID `10001`) matching the container user so bind-mounted permissions align cleanly.
- Installs Docker Engine and the Docker Compose plugin from Docker's official Ubuntu ARM64 apt repository.
- Configures Docker daemon JSON log rotation (`10m` max size, `5` files) in `/etc/docker/daemon.json`.
- Enables UFW with default-deny incoming and opens only ports `22/tcp`, `80/tcp`, `443/tcp`, and `443/udp`.
- Configures `fail2ban` for SSH and `unattended-upgrades` for security patches.
- Checks `BLOCK_DEVICE` with `blkid`, formats it as `ext4` only when uninitialized, adds a UUID `nofail,_netdev` entry to `/etc/fstab`, and mounts it at `/data`.
- Creates `/data/control`, `/data/tenants`, `/data/logs`, `/data/backups`, and `/etc/nexus/secrets` (`0700`).
- Generates `/etc/nexus/secrets/master.key` and `/etc/nexus/secrets/backup.key` (`0600`) if missing.
- Installs `/usr/local/bin/nexus-disk-guard.sh` and enables `nexus.service`, `nexus-backup.timer`, and `nexus-disk-guard.timer`.

> [!IMPORTANT]
> Immediately copy `/etc/nexus/secrets/master.key` and `/etc/nexus/secrets/backup.key` to an offline password manager outside the Oracle VM and outside the Cloudflare R2 backup bucket.
> Without `backup.key`, R2 archives cannot be decrypted; without `master.key`, encrypted tenant provider secrets cannot be read.

## Application configuration on the VM

Clone the repository as the `nexus` user and create `/opt/nexus/.env`:

```bash
sudo -u nexus git clone <repo-url> /opt/nexus
sudo -u nexus cp /opt/nexus/.env.production.example /opt/nexus/.env
sudo -u nexus chmod 0600 /opt/nexus/.env
```

Edit `/opt/nexus/.env` to set `BASE_DOMAIN`, `ALLOWED_HOSTS`, `CORS_ALLOW_ORIGINS`, `ACME_EMAIL`, transactional email credentials, Turnstile keys, and Cloudflare R2 credentials.
Keep `api,localhost,127.0.0.1` in `ALLOWED_HOSTS` so internal Docker healthchecks and Caddy's on-demand TLS `ask` request (`http://api:8000/internal/caddy/allow`) succeed.
Build and start the stack via systemd:

```bash
sudo -u nexus bash -c 'cd /opt/nexus && docker compose build'
sudo systemctl start nexus.service
sudo systemctl status nexus.service
```

## Caddy on-demand TLS and custom domains

`Caddyfile` uses a catch-all `https://` site block with `tls { on_demand }` and global `on_demand_tls { ask http://api:8000/internal/caddy/allow }`.
Before issuing a Let's Encrypt certificate for any hostname, Caddy sends a GET request to the internal `ask` endpoint (implemented by issue #39).
Unknown or suspended hosts receive a non-200 response and never trigger certificate issuance.
`/internal*` is explicitly blocked with HTTP 404 at the Caddy edge so the `ask` endpoint is reachable only on the internal Docker bridge network.

### DNS setup

- Create an `A` record for the apex (`BASE_DOMAIN`) and a wildcard `A` record (`*.BASE_DOMAIN`) pointing to the Oracle VM public IP.
- If using Cloudflare DNS in DNS-only (grey cloud) mode, Caddy terminates TLS directly with Let's Encrypt for all hosts including customer custom domains.
- If proxying the apex and first-level subdomains through Cloudflare (orange cloud), set Cloudflare SSL/TLS encryption mode to `Full (strict)` and keep custom domain hostnames DNS-only unless using Cloudflare for SaaS.
- Company custom domains point a `CNAME` to the base domain (or `A` record to the VM IP) after TXT ownership verification in NEXUS.

## Nightly backups and restore drill

Backups are executed nightly at `03:15 UTC` by `nexus-backup.timer` running the `backup` Compose service (`deploy/backup.sh`).
The script never copies live WAL files directly; it uses SQLite's online `.backup` API, validates every snapshot with `PRAGMA quick_check`, records a `manifest.json` and `SHA256SUMS`, encrypts the tarball with OpenSSL `aes-256-cbc` + PBKDF2 (200,000 iterations), uploads to Cloudflare R2 under `daily/` (and `weekly/` on Sundays), prunes beyond 7 daily / 4 weekly archives, and pings `BACKUP_HEARTBEAT_URL` if configured.

### Run a manual backup

```bash
cd /opt/nexus
docker compose --profile backup run --rm backup
```

For a local-only backup without R2 upload:

```bash
cd /opt/nexus
docker compose --profile backup run --rm backup backup --local-only
```

### Run a restore drill

Run a restore drill before pilot launch and after every schema migration.
Never restore directly over a live `/data` directory; always restore into a fresh scratch directory first.

1. Download the desired encrypted archive from Cloudflare R2 (or pick the latest local archive in `/data/backups/daily/`).
2. Run the verified restore command:

```bash
BACKUP_KEY_FILE=/etc/nexus/secrets/backup.key \
  bash /opt/nexus/deploy/backup.sh restore \
  /data/backups/daily/nexus-backup-daily-YYYYMMDDTHHMMSSZ.tar.gz.enc \
  /tmp/nexus-restore-drill
```

3. Confirm the output reports `SHA256SUMS` verification passed and `PRAGMA quick_check` returned `ok` for `control/` and every tenant database under `tenants/`.
4. Inspect sample rows in the restored databases, then delete the scratch directory:

```bash
rm -rf /tmp/nexus-restore-drill
```

### Full disaster recovery on a replacement VM

1. Provision a fresh Oracle VM and run `deploy/oracle/bootstrap.sh`.
2. Copy the offline backups of `master.key` and `backup.key` into `/etc/nexus/secrets/` (`0600`, owned by `nexus:nexus`).
3. Download the latest encrypted archive from Cloudflare R2 and restore it into `/tmp/nexus-restore`.
4. Stop `nexus.service` if running, copy restored files from `/tmp/nexus-restore/control/` to `/data/control/` and `/tmp/nexus-restore/tenants/` to `/data/tenants/`, fix ownership (`chown -R nexus:nexus /data`), and remove `/tmp/nexus-restore`.
5. Start `nexus.service`, verify `/health` and `/ready`, and update DNS `A` records to the new VM IP.

## Log rotation and disk-space guard

- Every Compose service sets `logging.driver: json-file` with `max-size: 10m` and `max-file: 5`.
- `/etc/docker/daemon.json` sets the same global defaults for all containers on the host.
- `nexus-disk-guard.timer` runs `/usr/local/bin/nexus-disk-guard.sh` every 15 minutes to check `/` and `/data` against `DISK_ALERT_THRESHOLD_PCT` (default `80`).
- When usage crosses the threshold, the guard logs a warning to syslog (`nexus-disk-guard`) and optionally posts a JSON payload to `DISK_ALERT_WEBHOOK_URL`.
- Check timer status and recent runs with `systemctl list-timers 'nexus-*'` and `journalctl -u nexus-disk-guard.service -n 20`.

## CI/CD setup

Two GitHub Actions workflows manage validation and deployment:

- `.github/workflows/ci.yml` (`CI`): Runs on every pull request and push to `main`.
  It executes backend `pytest`, frontend unit tests and Vite build, `bash -n` and `shellcheck` on deploy scripts, `docker compose config`, `caddy validate` on both production and local Caddyfiles, and an end-to-end local backup and restore drill.
- `.github/workflows/deploy.yml` (`Deploy`): Runs automatically only after `CI` finishes with `success` on `main` (or via manual `workflow_dispatch`).
  It pulls `main` on the Oracle VM, rebuilds containers, runs idempotent DB migrations if `db.migrations` is present, restarts with `docker compose up -d --remove-orphans`, verifies `/health` and `/ready`, and prunes dangling images.

### Required GitHub Actions secrets

Configure these secrets in the GitHub repository's `production` environment only after issues #34, #39, and #40 have merged:

| Secret | Required | Description |
|---|---|---|
| `DEPLOY_HOST` | Yes | Public IP or SSH hostname of the Oracle Cloud VM |
| `DEPLOY_USER` | Yes | Non-root deploy SSH username (`nexus`) |
| `DEPLOY_SSH_KEY` | Yes | Dedicated ED25519 private key authorized in `/home/nexus/.ssh/authorized_keys` |
| `DEPLOY_SSH_KNOWN_HOSTS` | Recommended | Output of `ssh-keyscan -H <DEPLOY_HOST>` for strict host-key verification |
| `DEPLOY_PORT` | No | SSH port (defaults to `22`) |
| `DEPLOY_APP_DIR` | No | Checkout directory on the VM (defaults to `/opt/nexus`) |
| `DEPLOY_HEALTH_HOST` | Recommended | Public HTTPS hostname to probe `/health` and `/ready` after restart |

## Routine operations and troubleshooting

### Restart and logs

```bash
sudo systemctl restart nexus.service
cd /opt/nexus && docker compose ps
cd /opt/nexus && docker compose logs -f --tail=100 api caddy
```

### Roll back a bad deployment

```bash
cd /opt/nexus
git log -n 5 --oneline
git checkout <previous-good-sha>
docker compose build
docker compose up -d --remove-orphans
```

### Certificate issuance failures

Check Caddy logs (`docker compose logs --tail=100 caddy`) and verify:

- DNS for the target host resolves to the Oracle VM public IP.
- Port `80/tcp` and `443/tcp` are open in both UFW and Oracle VCN Security Lists.
- The internal `ask` endpoint returns HTTP 200 for the domain: `docker compose exec caddy wget -S -O- "http://api:8000/internal/caddy/allow?domain=<host>"`.

### External provider outage

If an AI provider or webhook integration experiences an outage, NEXUS keeps serving cached ticket history from SQLite and queues durable jobs for retry without crashing the single API worker.
Monitor `/ready` with a free external check (such as UptimeRobot) and pair it with `BACKUP_HEARTBEAT_URL` (such as healthchecks.io) to catch silent failures.
