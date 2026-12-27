# 0013: Zero-cost cloud deployment on Vercel, Render, and Neon

## Status

Accepted as a supplemental zero-cost deployment option alongside Oracle Cloud Always Free (ADR 0001).
This decision does not replace or delete the Oracle Cloud Always Free Docker Compose and Caddy deployment path.

## Date

2026-12-27

## Context

ADR 0001 selected Oracle Cloud Always Free Ampere A1 as the primary always-on $0 production host.
In practice, Oracle Cloud requires credit card verification during account signup and frequently reports out-of-capacity errors for Ampere A1 instances in popular home regions.
Operators and pilot evaluators need a repeatable $0 public deployment path that requires no credit card verification, no custom domain purchase, and no persistent VM disk administration.
At the same time, Render Free containers have ephemeral filesystems, sleep after 15 minutes of inactivity, and assign separate hostnames (`*.onrender.com`) from static frontend hosts (`*.vercel.app`).
Without careful architecture, splitting frontend and backend across two hosts breaks host-only `__Secure-nexus_session` cookies, weakens CSP, and loses SQLite data on every restart.

## Decision

Supplement the Oracle Always Free stack with a first-class zero-cost cloud deployment topology using three managed free tiers:

1. **Vercel Free (`frontend/vercel.json`)** builds and serves the Vite React SPA and acts as the same-origin HTTPS edge proxy.
   Explicit rewrite rules forward all backend API, SSE (`/stream`), and webhook (`/webhook/:path*`) routes to the Render backend before the SPA fallback (`/(.*)` -> `/index.html`).
   SPA page routes (`/`, `/login`, `/signup`, `/onboarding`, `/settings`, `/admin`, `/terms`, `/privacy`, `/dpa`, `/subprocessors`, `/security`, `/status`) are never hijacked by API rewrites.
   Internal Caddy endpoints (`/internal/*`) are never proxied.
2. **Render Free (`render.yaml`)** builds and runs the existing single-worker Docker image (`Dockerfile`, `--workers 1`, binding `$PORT`) with `SINGLE_HOST_MODE=true`, `PRODUCTION_MODE=true`, `DOCS_ENABLED=false`, and `APP_PUBLIC_URL` pointing to the canonical Vercel URL.
   Sensitive configuration (`CONTROL_DATABASE_URL`, `NEXUS_MASTER_KEY`, email keys, and host allowlists) uses `sync: false` in `render.yaml` and is injected exclusively through the Render Dashboard.
3. **Neon Free PostgreSQL (`CONTROL_DATABASE_URL`)** provides durable, managed PostgreSQL with TLS (`sslmode=require`) from day 1.
   Both the control database tables and isolated per-tenant schemas live in Neon so Render container restarts, redeploys, or idle sleep never lose state.

## Consequences

- Operators can deploy a live, HTTPS-secured, multi-tenant NEXUS instance at $0 recurring cost with zero credit card verification and zero custom domain registration.
- Same-origin Vercel rewrites preserve host-only `HttpOnly` `Secure` session cookies (`__Secure-nexus_session`), per-session CSRF checks, Origin validation, and strict CSP (`connect-src 'self'`) without relaxing CORS.
- Per-tenant Intercom webhooks work without wildcard DNS via single-host path routing (`/webhook/intercom/<tenant_slug>`).
- Database durability and automated platform storage management are handled by Neon PostgreSQL instead of ephemeral container disks.
- Render Free instances spin down after 15 minutes of inactivity and incur a 30 to 50 second cold start on the next request.
- Idle browser SSE connections disconnect when Render sleeps and rely on client-side reconnection once the service wakes.
- The first webhook received while Render is asleep may hit the caller's HTTP timeout before the container finishes waking, relying on Intercom's automatic webhook retry delivery.
- Moving to always-on compute requires zero database migration and zero application code changes: upgrade the Render web service to Render Starter ($7/month) or deploy the same Docker image and `CONTROL_DATABASE_URL` onto an Oracle Always Free VM.

## Alternatives considered

| Option | Why it was rejected or deferred |
|---|---|
| Replace Oracle Always Free completely | Oracle Always Free remains the only $0 option with true 24/7 always-on compute and zero cold starts once provisioned |
| Cross-origin Vercel frontend + Render API via CORS | Breaks host-only `__Secure-nexus_session` cookies on third-party cookie restrictions and requires wider CSP and CORS origins |
| Render Free with local SQLite on ephemeral disk | Loses all tenants, sessions, tickets, and secrets on every redeploy or sleep restart |
| Vercel Serverless Functions for FastAPI backend | Request-scoped execution conflicts with the durable background job runner and long-lived SSE `/stream` connections |
| Fly.io or Railway free tier | Requires payment details or provides time-limited trial credits rather than a permanent free tier |

## Validation

- [x] `render.yaml` validates cleanly as YAML and enforces `runtime: docker`, `plan: free`, `PRODUCTION_MODE=true`, `SINGLE_HOST_MODE=true`, `DOCS_ENABLED=false`, and `sync: false` for all secrets (`tests/test_cloud_manifests.py`).
- [x] `frontend/vercel.json` validates cleanly as JSON, proxies all backend API routes before the SPA fallback, preserves all SPA page routes, excludes `/internal/*`, and sets security headers matching `Caddyfile` (`tests/test_cloud_manifests.py`).
- [x] `.env.cloud.example` documents all required cloud variables without hardcoded secrets or wildcard allowlists (`tests/test_cloud_manifests.py`).
- [x] CI validates `render.yaml`, `frontend/vercel.json`, and `.env.cloud.example` in `.github/workflows/ci.yml`.
- [ ] Complete a live smoke deployment following `docs/deploy/runbooks/vercel-render-neon.md` and verify signup, login, onboarding, `/health`, `/ready`, and webhook delivery.

## Risks

- Render Free 15-minute idle sleep degrades first-request UX and can delay initial webhook processing until retry.
- Neon Free storage, compute-hour, or connection limits may throttle heavy pilot usage.
- Vercel Hobby tier restricts commercial production usage under Vercel's fair use guidelines.
- Misconfiguring `ALLOWED_HOSTS` or `APP_PUBLIC_URL` after swapping Vercel/Render hostnames will reject requests with 404 or generate broken email links.

## Mitigations

- Document the cold-start trade-off clearly in the operator runbook and verify health endpoints before inviting pilot users.
- Keep `CONTROL_DATABASE_URL` on standard PostgreSQL with `sslmode=require` so operators can migrate between Neon, Supabase, or self-hosted Postgres without code changes.
- Keep the Oracle Always Free deployment (ADR 0001) and Render Starter upgrade path ready whenever always-on availability or commercial hosting terms are required.
- Validate manifests and required environment keys automatically in CI and pytest.

## Sources

- [ADR 0001: Host on Oracle Cloud Always Free](0001-hosting-oracle-always-free.md)
- [ADR 0008: Single-worker runtime, durable jobs, and SSE](0008-runtime-single-worker-durable-jobs-and-sse.md)
- [ADR 0012: Scaling path: Redis, worker, and Postgres](0012-scaling-path-redis-worker-postgres.md)
- [Render Blueprint specification](https://render.com/docs/blueprint-spec)
- [Render Free tier limits](https://render.com/docs/free)
- [Vercel project configuration (vercel.json)](https://vercel.com/docs/project-configuration)
- [Neon Free plan documentation](https://neon.tech/docs/introduction/plans)
