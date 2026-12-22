# 0010: Security hardening

## Status

Accepted for the controls implemented in issue #35.
Follow-up authentication, tenant isolation, host gating, and secret scoping controls were subsequently completed in issues #34, #39, #40, and #41.

## Date

2026-12-19

## Context

The application was built for a local demo.
It had no authentication, wildcard CORS, a demo webhook bypass, process-global secrets, and open dashboard routes.
Exposing it to the internet without changes would leak every ticket and customer email.

## Decision

Apply the following controls now:
- Host allowlisting with a 404 for unknown hosts.
- Explicit CORS origins, with `*` rejected.
- Security headers: HSTS in production, CSP, nosniff, referrer policy, frame denial, permissions policy, and COOP.
- API docs disabled in production.
- Demo webhook bypass restricted to local development with no base domain.
- Request body size limits.
- In-memory rate limits for general API and webhook traffic.
- `/ready` checks for SQLite, the data directory, and disk space.
- Structured JSON logs with request IDs and redaction of tokens, cookies, signatures, and emails.
- Dependency and static-analysis scanning in CI.

Do not expose the app publicly until authentication, tenant isolation, and per-tenant secrets are complete.

## Threat model

| Threat | Control implemented | Remaining / ongoing work |
|---|---|---|
| Host header attack | Host allowlist and dynamic custom domain validation (#35, #39, #43) | Live TLS verification on Oracle (#36) |
| Cross-site API access | No wildcard CORS, same-origin deployment, host-only cookies, CSRF checks (#35, #40) | Ongoing regression coverage |
| Forged webhook | HMAC plus local-only bypass gate and per-tenant secrets (#35, #41, #42) | Live Intercom webhook test (#45) |
| Data leak between tenants | Per-tenant SQLite DBs, host routing, tenant-scoped SSE (#34, #39) | Ongoing isolation tests |
| Unauthorized dashboard access | Argon2id auth, opaque sessions, CSRF, email verification (#39, #40) | Post-launch TOTP/OIDC (#44) |
| Secret exposure in logs | Redaction, no body logging, AES-256-GCM secret store (#35, #41) | Owner rotation of local `.env` keys (#35) |
| Oversized request | App body limit and Caddy edge limit (#35, #36) | Live edge check (#36) |
| Brute force | Rate limits, login lockout, daily signup cap, Turnstile (#35, #40) | Live monitoring (#45) |
| Dependency vulnerability | CI scans and remediated lockfiles (#35) | Ongoing CI monitoring |

## Audit results on 2026-12-22

These are measured findings after the dependency remediation pass, replacing the 2026-12-19 baseline (43 Python vulnerabilities, 12 npm production vulnerabilities, and 1 medium / 2 low Bandit findings).

| Check | Result |
|---|---|
| `pip-audit -r requirements.txt` | 0 known vulnerabilities |
| `pip-audit` on exported `uv.lock` | 0 known vulnerabilities |
| `npm audit --omit=dev` | 0 vulnerabilities |
| `npm audit` (including devDependencies) | 0 vulnerabilities |
| `bandit -r agents api coral db integrations models pipeline` | 0 high, 0 medium, 6 low |

Build-only frontend packages (`shadcn` and `@tailwindcss/vite`) were moved to `devDependencies`, and Vite, Vitest, jsdom, and `@vitejs/plugin-react` were upgraded to clean releases.
Python dependencies in `pyproject.toml`, `uv.lock`, and `requirements.txt` were upgraded and synchronized to eliminate all known vulnerabilities across FastAPI, Starlette, LangGraph, LangChain Core, LangSmith, python-dotenv, pytest, and transitive packages.

## Consequences

- The app is no longer safe only because it runs on localhost.
- Production behavior is explicit and fails closed for unknown hosts.
- Some controls are duplicated in application code now and will be duplicated at Caddy later.
- The audit baseline is visible and must be tracked rather than ignored.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Rely on Caddy and Cloudflare only | Does not protect direct app access or tests |
| Add auth in the same change | Too large and risks blocking the hardening work |
| Disable all non-webhook routes | Safer, but breaks the dashboard before auth exists |
| Leave demo bypass enabled | Unacceptable on a public host |

## Validation

- [x] A production-mode demo bypass returns 401.
- [x] Wildcard CORS is rejected.
- [x] Unknown hosts return 404.
- [x] Security headers are present.
- [x] Docs are disabled in production.
- [x] Oversized bodies return 413.
- [x] Rate limits return 429 with `Retry-After`.
- [x] `/ready` returns 503 when a dependency check fails.
- [x] Secrets and emails are redacted from logs.
- [x] Backend tests pass.
- [x] Dependency upgrades and a clean audit.
- [x] Authentication and tenant isolation (completed in #34, #39, #40, and #41).

## Sources

- [Starlette TrustedHostMiddleware](https://starlette.dev/middleware/)
- [FastAPI security documentation](https://fastapi.tiangolo.com/tutorial/security/)
- [OWASP Secure Headers Project](https://owasp.org/www-project-secure-headers/)
- [Caddy security headers](https://caddyserver.com/docs/caddyfile/directives/header)
