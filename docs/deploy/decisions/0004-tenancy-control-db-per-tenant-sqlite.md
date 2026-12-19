# 0004: Control database plus one SQLite database per tenant

## Status

Accepted.

## Date

2026-12-19

## Context

The current application is single-tenant.
It uses one SQLite file with a globally unique `ticket_id`, global provider secrets, and global demo and live behavior.
Companies need isolated data and a safe way to export or delete their workspace.
The first launch is small and must stay at $0.

## Decision

Use a control database for global state and one SQLite database per tenant for company data.

Control database:
tenants, users, sessions, email tokens, tenant secrets, jobs, audit log, and platform admins.

Tenant database:
the existing `incidents`, `ticket_reviews`, and `review_actions` tables.

Tenant resolution:
read `Host`, strip the port, and match either `{slug}.base` or a verified custom domain.
Store the resolved tenant in a request context.
Resolve the tenant database path from that context.

Authorization:
require both a valid tenant host and a session whose tenant matches the host.
Never accept a tenant ID from the request body or query string.

SSE:
key subscribers by tenant and broadcast only to that tenant's queues.

## Consequences

- Physical database isolation makes cross-tenant reads and deletes safer.
- The existing incident schema and most queries stay unchanged.
- A tenant database can be backed up, exported, or deleted on its own.
- The application must run tenant migrations on creation and startup.
- Cross-tenant analytics require a separate aggregation job.
- SQLite write concurrency remains a limit, but it is acceptable for a small number of companies.

## Alternatives considered

| Option | Trade-off |
|---|---|
| One shared database with `tenant_id` columns | Simpler schema, but a missing filter leaks data and there is no physical isolation |
| Postgres with row-level security | Strong isolation and concurrency, but a larger migration and another service |
| One container and database per tenant | Strongest isolation, but heavy operations on 2 OCPU and 12 GB |
| Separate deployments per company | Maximum isolation, but defeats a shared subdomain product |

## Validation

- [ ] Create two tenants with the same `ticket_id` and confirm no collision.
- [ ] Confirm a query in tenant A cannot read tenant B.
- [ ] Confirm a session cookie from tenant A fails on tenant B.
- [ ] Confirm an SSE client on tenant A never receives tenant B events.
- [ ] Confirm tenant export and delete affect only one tenant.
- [ ] Confirm migrations are idempotent.

## Risks

- A request context bug could open the wrong database.
- Per-tenant database count grows with customers.
- SQLite is not a distributed database.

## Mitigations

- Make the repository layer require an explicit tenant context.
- Add cross-tenant tests in CI.
- Keep a documented migration path to Postgres.
- Back up each tenant database independently.
