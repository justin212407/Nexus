# 0010: Security hardening

## Status

Accepted for the controls implemented in issue #35.
Authentication, tenant isolation, and secret scoping remain deferred to issues #34, #39, and #40.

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

| Threat | Current control | Remaining work |
|---|---|---|
| Host header attack | Host allowlist | Dynamic custom domain validation in #39 |
| Cross-site API access | No wildcard CORS and same-origin deployment | Cookie and CSRF work in #40 |
| Forged webhook | HMAC plus local-only bypass gate | Per-tenant secret in #41 |
| Data leak between tenants | Not implemented | #34 and #39 |
| Unauthorized dashboard access | Not implemented | #40 |
| Secret exposure in logs | Redaction and no body logging | Secret store in #41 |
| Oversized request | Body limit | Edge limit in #36 |
| Brute force | In-memory rate limit | Login lockout in #40 |
| Dependency vulnerability | CI scans | Upgrade plan before launch |

## Audit baseline on 2026-12-19

These are measured findings, not guesses.
They must be resolved or explicitly accepted before public launch.

| Check | Result |
|---|---|
| `pip-audit -r requirements.txt` | 43 known vulnerabilities in 7 packages, including Starlette, LangGraph, LangChain Core, python-dotenv, pytest, langsmith, and orjson |
| `npm audit --omit=dev` | 12 vulnerabilities, including 4 critical, 1 high, and 7 moderate |
| `bandit -r agents api coral db integrations models pipeline` | 0 high, 1 medium, 2 low |

The npm audit includes build tooling pulled through the `shadcn` package.
Move build-only packages to dev dependencies and upgrade Vite and Vitest before production.
The Python findings require a dependency upgrade pass and a regression test run.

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
- [ ] Dependency upgrades and a clean audit.
- [ ] Authentication and tenant isolation.

## Sources

- [Starlette TrustedHostMiddleware](https://starlette.dev/middleware/)
- [FastAPI security documentation](https://fastapi.tiangolo.com/tutorial/security/)
- [OWASP Secure Headers Project](https://owasp.org/www-project-secure-headers/)
- [Caddy security headers](https://caddyserver.com/docs/caddyfile/directives/header)
