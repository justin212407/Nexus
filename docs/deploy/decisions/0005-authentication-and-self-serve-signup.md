# 0005: Authentication and self-serve signup

## Status

Accepted.

## Date

2026-12-19

## Context

The current dashboard API has no authentication.
Anyone who can reach it can read tickets and customer emails.
Companies will sign up themselves and need a safe account boundary.
The product must stay free and must resist basic signup abuse.

## Decision

Implement self-serve company signup with:
- Argon2id password hashing.
- Opaque session tokens stored as SHA-256 hashes.
- Host-only `__Secure-nexus_session` cookies with `Secure`, `HttpOnly`, `SameSite=Lax`, and `Path=/`.
- CSRF tokens and an Origin check for state-changing requests.
- Email verification with single-use, expiring tokens.
- Password reset that revokes all sessions.
- Cloudflare Turnstile on signup.
- Per-IP and per-email rate limits, login lockout, and a daily tenant cap.
- Reserved slugs and a platform admin suspension control.

Do not set a parent-domain cookie.
A session for `acme.base` must not work on `other.base`.

## Consequences

- Each company has an isolated login boundary.
- Email delivery is required for signup and reset.
- A free email sender may have weak deliverability on a free base domain.
- Turnstile and rate limits add friction but reduce abuse.
- Self-serve signup requires an admin suspension and deletion path.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Invite-only, admin-provisioned accounts | Fastest and safest, but the user chose self-serve |
| Supabase Auth free tier | Fast, but another service and a data processor |
| Auth0 or Clerk | Good UX, but paid beyond small free limits |
| Google or Microsoft OIDC only | Good for companies, but not universal and still needs account linking |
| HTTP Basic auth | Not acceptable for a multi-tenant product |

## Validation

- [ ] Signup, verification, login, logout, and reset work end to end.
- [ ] A verification or reset token cannot be reused.
- [ ] A session from tenant A fails on tenant B.
- [ ] A suspended tenant cannot log in or receive webhooks.
- [ ] Turnstile and rate limits reject automated signup attempts.
- [ ] Error messages do not reveal whether an account exists.

## Risks

- Email deliverability on a free domain.
- Signup abuse and subdomain squatting.
- Password reset and verification links leaking through referrers or logs.

## Mitigations

- Use one-time tokens, short expiry, and no token logging.
- Use `Referrer-Policy` and host-only cookies.
- Add Turnstile, rate limits, reserved slugs, and admin suspension.
- Support company custom domains for better brand trust.

## Sources

- [FastAPI security documentation](https://fastapi.tiangolo.com/tutorial/security/)
- [Cloudflare Turnstile plans](https://developers.cloudflare.com/turnstile/plans/)
- [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)
