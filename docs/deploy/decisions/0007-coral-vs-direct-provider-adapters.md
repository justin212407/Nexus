# 0007: Coral versus direct provider adapters

## Status

Proposed.
This is a Phase 0 decision gate, not a final choice.

## Date

2026-12-19

## Context

Nexus is built around Coral SQL 0.15.4.
The local setup stores Coral source credentials in the macOS Keychain.
The installed version is pinned because upstream Coral v1 replaced SQL execution with a different runtime.
A production multi-tenant deployment needs per-tenant credentials and a Linux host.
Per-tenant workspace isolation and non-interactive Linux credential provisioning are unverified.

## Decision

Run the Phase 0 Coral spike before production code depends on Coral.
Use Coral only if all of the following are proven:
- Coral SQL 0.15.4 runs on Ubuntu ARM as a non-root user.
- Credentials can be provisioned non-interactively without putting tokens on a command line.
- Two workspaces can be isolated and queried independently.
- A failure in one workspace does not affect another.
- The installation can be pinned and reproduced in the container image.

If any condition fails, implement direct adapters for Intercom, Sentry, and GitHub.
Keep Coral as an optional adapter for the owner demo.

## Decision matrix

| Criterion | Coral | Direct adapters |
|---|---|---|
| Per-tenant credentials | Unverified | Explicit |
| Linux ARM support | Unverified | Portable Python |
| Non-interactive provisioning | Unverified | Straightforward |
| Testability | Subprocess and CLI output | HTTP mocks and fixtures |
| Timeout and retry control | Limited | Explicit |
| Dependency risk | Pinned hackathon CLI | Normal provider SDKs or HTTP |
| Keeps the existing architecture | Yes | No |
| Time to production | Lower if spike passes | Higher initial work |

## Consequences

- The production data layer may diverge from the README's Coral-only story.
- A direct adapter must preserve the existing 18-column signal contract.
- Coral remains useful for the demo and the owner workspace.
- The decision must be recorded in the Phase 0 memo with evidence.

## Validation

- [ ] Run the commands in `runbooks/coral-linux-spike.md`.
- [ ] Record the observed Coral version, credential location, and workspace behavior.
- [ ] Create two workspaces with different sources.
- [ ] Query each workspace and confirm no cross-workspace data.
- [ ] Remove one workspace and confirm the other still works.
- [ ] Decide Coral or direct adapters and update this ADR.

## Evidence in the repository

- `.local/SETUP.txt` records Coral SQL 0.15.4 and macOS Keychain credentials.
- `plans/live-source-setup.md` records the pinned SQL release and upstream v1 change.
- `coral/client.py` invokes `coral sql` as a subprocess with a workspace argument.
- `coral/live_sources.py` supports only Intercom, Sentry, and GitHub in live mode.

## Sources

- Local Coral SQL setup notes in the operator environment, not tracked on `main`.
- [Coral client implementation](../../../coral/client.py)
