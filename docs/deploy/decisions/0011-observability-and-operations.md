# 0011: Observability and operations

## Status

Accepted.

## Date

2026-12-19

## Context

A free single-VM deployment still needs to detect downtime, disk pressure, failed backups, certificate expiry, and provider failures.
Paid observability is out of scope.
Company data must not be sent to a third party without a reason.

## Decision

Use:
- `/health` for liveness.
- `/ready` for database, data directory, disk, and worker readiness.
- Structured JSON logs with request IDs and redaction.
- Docker log rotation.
- UptimeRobot or a similar free external uptime check.
- healthchecks.io or a similar free heartbeat for backups and the worker.
- A free certificate-expiry check.
- An operator runbook for restart, migration, restore, certificate failure, and provider outage.
- A status note for pilot companies.

Do not send customer ticket content to a third-party observability service by default.

## Consequences

- Operators can detect common failures without a paid platform.
- Logs stay local and must be rotated.
- There is no full distributed tracing.
- A single VM has no built-in redundancy.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Sentry free tier | Useful for exceptions, but may receive customer data and needs scrubbing |
| Grafana Cloud free | Good dashboards, more setup and data processing |
| Prometheus and Grafana on the VM | Powerful, but consumes the same limited resources |
| No monitoring | Unacceptable for companies |

## Validation

- [ ] Uptime check alerts on a stopped API.
- [ ] `/ready` alerts on a missing database or low disk.
- [ ] Backup heartbeat alerts when a backup is missed.
- [ ] Certificate expiry alert fires before renewal failure.
- [ ] Logs rotate and do not fill the disk.
- [ ] The runbook is tested on a fresh VM.

## Sources

- [UptimeRobot free plan](https://uptimerobot.com/pricing/)
- [healthchecks.io](https://healthchecks.io/)
- [Docker logging drivers](https://docs.docker.com/config/containers/logging/configure/)
