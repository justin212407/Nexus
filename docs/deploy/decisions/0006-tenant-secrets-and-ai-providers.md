# 0006: Encrypted per-tenant secrets and AI providers

## Status

Accepted.

## Date

2026-12-19

## Context

The current application reads one set of Intercom, Sentry, GitHub, and LLM credentials from process environment variables.
A multi-tenant deployment cannot use one global key.
Free LLM tiers are too small for multiple companies.
Companies already have their own provider accounts.

## Decision

Each company supplies its own Intercom, Sentry, GitHub, and LLM credentials.
Store secrets encrypted at rest in the control database with AES-GCM or Fernet.
Load the master key from a host file or Docker secret with mode 0600.
Keep non-secret provider configuration, such as the Sentry organization and GitHub repository, in tenant settings.
Build the LLM client per tenant and per request.
Support Anthropic, OpenRouter, and generic OpenAI-compatible endpoints.
Validate each credential with a small provider call during onboarding.
Redact secrets from logs and error responses.
Support rotation and deletion of every secret.

## Consequences

- The operator pays nothing for AI usage.
- Each company controls its own provider access and rate limits.
- Onboarding has more steps and can fail on bad credentials.
- Secret encryption and rotation become part of the operator runbook.
- The master key becomes a critical backup and recovery item.

## Alternatives considered

| Option | Trade-off |
|---|---|
| One shared LLM key | Simple onboarding, but the operator absorbs cost and free tiers do not scale |
| One shared provider workspace | Cross-company data risk and no isolation |
| OAuth connect flow | Best UX, but more provider app registration and token refresh work |
| Environment variables per tenant | Operationally unmanageable at scale |
| Plaintext secrets in the database | Unacceptable |

## Validation

- [ ] Secrets are ciphertext in the control database.
- [ ] The master key is not in the repository, image, database, or logs.
- [ ] A wrong master key fails closed.
- [ ] Onboarding rejects invalid credentials and accepts valid ones.
- [ ] Rotation takes effect on the next job without a restart.
- [ ] No token appears in test snapshots or log captures.

## Sources

- [cryptography documentation](https://cryptography.io/en/latest/)
- [OpenRouter free model limits](https://openrouter.ai/blog/tutorials/free-llm-apis-compared/)
- [FastAPI settings and secrets](https://fastapi.tiangolo.com/advanced/settings/)
