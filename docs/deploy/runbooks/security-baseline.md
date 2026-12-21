# Security baseline

## Purpose

This is the pre-launch security checklist for the zero-cost deployment.
It separates controls implemented in issue #35 from controls that depend on issues #34, #39, #40, and #41.

## Implemented in issue #35

- [x] Host allowlisting with a 404 for unknown hosts.
- [x] Explicit CORS origins and rejection of `*`.
- [x] HSTS in production.
- [x] CSP, nosniff, referrer policy, frame denial, permissions policy, and COOP.
- [x] API docs disabled in production.
- [x] Demo bypass restricted to local development with no base domain.
- [x] Request body size limits.
- [x] General and webhook rate limits.
- [x] `/ready` checks for database, directory, and disk.
- [x] JSON logs with request IDs and redaction.
- [x] Security scanning workflow.
- [x] Tests for bypass, CORS, hosts, headers, docs, body size, rate limits, readiness, redaction, and request IDs.

## Required before public launch

### Authentication and sessions

- [ ] Argon2id password hashing.
- [ ] Server-side sessions with hashed tokens.
- [ ] Host-only secure cookies.
- [ ] CSRF protection and Origin checks.
- [ ] Email verification and password reset.
- [ ] Turnstile and signup rate limits.
- [ ] Login lockout and account enumeration protection.
- [ ] Platform admin suspension.

Owner: issue #40.

### Tenant isolation

- [ ] Control database and per-tenant database routing.
- [ ] Host-based tenant resolution.
- [ ] Tenant-scoped SSE.
- [ ] Auth on every dashboard route.
- [ ] Cross-tenant tests.
- [ ] Audit log.

Owner: issues #34 and #39.

### Secrets

- [ ] Encrypted tenant secrets at rest.
- [ ] Master key outside the repository and database.
- [ ] Onboarding validation for every provider.
- [ ] Secret rotation and deletion.
- [ ] Log and error redaction verified with real provider errors.

Owner: issue #41.

### Edge and transport

- [ ] Caddy TLS and automatic renewal.
- [ ] HTTP to HTTPS redirect.
- [ ] HSTS after TLS is stable.
- [ ] SSE buffering disabled.
- [ ] Request body limit at the edge.
- [ ] Unknown tenant hosts are rejected by the Caddy `ask` endpoint and no certificate is issued.
- [ ] An HTTP 404 is verified separately on a host that already has a certificate or over plain HTTP.
- [ ] Cloudflare proxy mode and origin certificate verified.

Owner: issue #36.

### Data protection

- [ ] Encrypted nightly backups.
- [ ] Restore drill.
- [ ] Tenant export and deletion.
- [ ] Retention policy.
- [ ] DPA and subprocessor list.
- [ ] Privacy policy and terms.

Owner: issues #45 and #9.

### Dependencies

- [ ] Resolve the `pip-audit` findings.
- [ ] Resolve the `npm audit` findings.
- [ ] Re-run Bandit and Trivy.
- [ ] Pin and review the final dependency set.

Current baseline on 2026-12-19:
- `pip-audit` reports 43 known vulnerabilities in 7 packages.
- `npm audit --omit=dev` reports 12 vulnerabilities, including 4 critical.
- Bandit reports 0 high, 1 medium, and 2 low.

### Operations

- [ ] Uptime check.
- [ ] Disk and memory alerts.
- [ ] Certificate expiry alert.
- [ ] Backup heartbeat.
- [ ] Incident runbook.
- [ ] Log rotation.
- [ ] Access review for SSH, Cloudflare, Oracle, and email.

## Commands

Activate the project virtual environment first, then run:

```bash
python -m pytest -q
(cd frontend && NODE_ENV=test npm test -- --run && npm run build)
uvx pip-audit -r requirements.txt
uvx bandit -r agents api coral db integrations models pipeline security -lll
(cd frontend && npm audit --omit=dev)
```

## Launch gate

Do not point a public company subdomain at the app until:
- Authentication and tenant isolation are merged.
- Secrets are encrypted and scoped per tenant.
- Dependency findings are resolved or explicitly accepted in writing.
- A backup restores successfully.
- The security tests pass on the deployment branch.
