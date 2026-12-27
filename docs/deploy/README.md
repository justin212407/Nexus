# Deployment

This directory records how Nexus is deployed, why each decision was made, and what still needs live validation.

Status: Phase 0 and Phase 1 are in progress.
The application hardening in issue #35 is implemented.
Authentication and tenant isolation in issues #34, #39, and #40 are not implemented yet.
Do not expose the current application publicly until those issues land.

## Production architecture

```
Internet
  |
  v
Cloudflare DNS and optional proxy
  |
  v
Caddy on Oracle Cloud Always Free
  - TLS for the base domain, tenant subdomains, admin, and verified custom domains
  - serves the built frontend
  - proxies API, SSE, and webhook routes
  |
  v
FastAPI, one uvicorn worker
  - host-based tenant resolution
  - auth and sessions
  - dashboard API
  - tenant webhook ingress
  - tenant-scoped SSE
  - durable job runner
  |
  +--> control.db (tenants, users, sessions, jobs, encrypted secrets, audit)
  +--> per-tenant SQLite database
  +--> per-tenant Intercom, Sentry, GitHub, and LLM credentials
  +--> encrypted nightly backups to Cloudflare R2
```

## Decision log

| ADR | Decision | Status |
|---|---|---|
| [0001](decisions/0001-hosting-oracle-always-free.md) | Oracle Cloud Always Free ARM as production host | Accepted for validation |
| [0002](decisions/0002-domain-and-tls-strict-zero-cost.md) | Strict $0 base domain plus company custom domains | Accepted for validation |
| [0003](decisions/0003-edge-proxy-caddy-and-cloudflare.md) | Caddy edge with Cloudflare DNS | Accepted |
| [0004](decisions/0004-tenancy-control-db-per-tenant-sqlite.md) | Control database plus one SQLite database per tenant | Accepted |
| [0005](decisions/0005-authentication-and-self-serve-signup.md) | Self-serve signup with server-side sessions | Accepted |
| [0006](decisions/0006-tenant-secrets-and-ai-providers.md) | Encrypted per-tenant provider and LLM credentials | Accepted |
| [0007](decisions/0007-coral-vs-direct-provider-adapters.md) | Coral versus direct provider adapters | Proposed, Phase 0 gate |
| [0008](decisions/0008-runtime-single-worker-durable-jobs-and-sse.md) | One worker with durable jobs and in-process SSE | Accepted for MVP |
| [0009](decisions/0009-backups-and-recovery.md) | SQLite online backups to Cloudflare R2 | Accepted |
| [0010](decisions/0010-security-hardening.md) | Security baseline and current implementation status | Accepted |
| [0011](decisions/0011-observability-and-operations.md) | Free observability and operator runbooks | Accepted |
| [0012](decisions/0012-scaling-path-redis-worker-postgres.md) | Redis, worker, and Postgres scaling triggers | Proposed |
| [0013](decisions/0013-vercel-render-neon-zero-cost-deployment.md) | Supplemental zero-cost cloud deployment on Vercel, Render, and Neon | Accepted |

## Research and runbooks

- [Phase 0 feasibility](research/phase-0-feasibility.md) covers Oracle, domain, TLS, email, and the Coral decision gate.
- [Phase 0 browser checklist](runbooks/phase-0-browser-checklist.md) lists what the user must do with a browser and what the agent can do when present.
- [Security baseline](runbooks/security-baseline.md) maps implemented and deferred controls to issues.
- [Coral Linux spike](runbooks/coral-linux-spike.md) contains exact commands and the decision rule.
- [Vercel + Render + Neon zero-cost runbook](runbooks/vercel-render-neon.md) provides a step-by-step zero-card deployment guide using Neon Free PostgreSQL, Render Free Docker hosting, and Vercel Free same-origin API proxying.

## What is implemented today

- `create_app()` in `main.py` builds the app with security middleware.
- Demo webhook bypass requires `DEMO_MODE`, `LOCAL_DEV_BYPASS`, no base domain, and not production mode.
- Wildcard CORS is removed. An explicit origin allowlist is required for cross-origin access.
- Host allowlisting rejects unknown hosts with 404.
- Security headers include HSTS in production, CSP, nosniff, frame denial, referrer policy, permissions policy, and COOP.
- API docs are disabled in production.
- Request body size limits and in-memory rate limits are enforced.
- `/ready` checks SQLite, the data directory, and free disk space.
- Structured JSON logs include request IDs and redact secrets and emails.
- `.github/workflows/security.yml` runs dependency audits, Bandit, and Trivy.

## What is still external or manual

- Oracle signup, card verification, and A1 capacity confirmation.
- EU.org or student-pack domain registration and DNS delegation.
- Cloudflare zone setup if the domain allows nameserver delegation.
- Brevo or Resend account and domain authentication.
- Coral Linux ARM and per-workspace credential validation.

## Non-negotiables

- No company data may cross tenant boundaries in API responses, SSE events, logs, or backups.
- No public deployment before auth, tenant isolation, and secret scoping are complete.
- No paid recurring service under the strict $0 requirement.
- No secret in the repository, the container image, or a log line.
- No fictional fallback brief in live mode.

## Cost model

| Item | Choice | Recurring cost |
|---|---|---|
| Compute | Oracle Always Free A1 | $0 |
| Block storage | Oracle 200 GB Always Free | $0 |
| DNS and TLS | Cloudflare free plus Caddy | $0 |
| Email | Brevo or Resend free tier | $0 |
| Backups | Cloudflare R2 free tier | $0 |
| Monitoring | UptimeRobot and healthchecks.io free | $0 |
| Base domain | EU.org or GitHub Student Pack | $0 |
| LLM | Company-owned API key | $0 to the operator |
| Company custom domains | Company-owned | $0 to the operator |

## Sources

- [Oracle Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- [Oracle 2026 A1 limit change](https://www.infoq.com/news/2026/07/oracle-cloud-free-tier-limits/)
- [Cloudflare free plan](https://www.cloudflare.com/plans/free/)
- [Caddy documentation](https://caddyserver.com/docs/)
- [EU.org policy](https://nic.eu.org/policy.html)
