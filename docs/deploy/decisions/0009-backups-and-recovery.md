# 0009: Backups and recovery

## Status

Accepted.

## Date

2026-12-19

## Context

SQLite with WAL is the tenant data store.
A single VM is a single point of failure.
Oracle offers no SLA.
Companies need their ticket history to survive a lost instance.
Backups must stay at $0.

## Decision

Run a nightly online backup of the control database and every tenant database.
Use SQLite's `.backup` command, not a raw file copy of a live WAL database.
Encrypt the backup before upload.
Upload to Cloudflare R2 free tier.
Retain seven daily backups and four weekly backups.
Run a restore drill before the pilot and after any schema change.
Send a backup heartbeat to a free monitoring service.
Keep the encryption key and master secret outside the backup bucket.

## Consequences

- A lost VM can be rebuilt and restored.
- R2's free tier is sufficient for a small number of tenants.
- The backup key becomes a critical recovery secret.
- Restore testing adds operational work.
- Point-in-time recovery is not available with this approach.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Litestream continuous replication | Better recovery point, more moving parts and configuration |
| Raw file copy | Unsafe with WAL and concurrent writes |
| Oracle Object Storage | Viable, but keeps backups inside the same provider |
| Postgres with WAL archiving | Stronger recovery, more operations |
| No backup | Unacceptable |

## Validation

- [ ] A nightly backup runs and uploads.
- [ ] The upload is encrypted and unreadable without the key.
- [ ] A tenant database restores into a fresh directory.
- [ ] The restored database passes integrity and tenant isolation tests.
- [ ] Retention deletes old backups.
- [ ] A missed backup triggers an alert.

## Sources

- [SQLite backup API](https://www.sqlite.org/backup.html)
- [SQLite WAL](https://www.sqlite.org/wal.html)
- [Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/)
