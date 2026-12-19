# Coral Linux spike

## Purpose

Decide whether Coral SQL 0.15.4 can be the production multi-tenant data layer.
Do not run this against real company credentials.
Use read-only test tokens and disposable workspaces.

## Prerequisites

- Ubuntu 24.04 on Arm.
- A non-root deploy user.
- Docker optional, but the final test must run the way production will run it.
- The exact Coral SQL 0.15.4 installation method for Linux Arm, verified against the vendor release.
- A test GitHub, Intercom, or Sentry token with read-only scope.

## Safety rules

- Never put a token on a command line where `ps` can see it.
- Never paste a token into the repository or a shell transcript.
- Use disposable workspaces and revoke test tokens afterward.
- Do not download and execute an unverified install script.
- Verify the release checksum if the vendor publishes one.

## Commands

```bash
uname -a
id
coral --version
coral --help
coral source --help
coral workspace --help
```

If a workspace command does not exist, use the CLI's documented workspace flag.
The application currently uses `coral --workspace <name> sql ...`.

### Credential storage

```bash
find "$HOME/.config" "$HOME/.local/share" "$HOME/.coral" -maxdepth 4 -iname '*coral*' 2>/dev/null
```

If the CLI uses the system keyring, confirm it works in a non-graphical session.
If it uses the macOS Keychain only, record that as a failure for Linux production.

### Two workspaces

```bash
coral --workspace nexus-a sql "SELECT 1 AS ok" --format json
coral --workspace nexus-b sql "SELECT 1 AS ok" --format json
```

Add a source to workspace A using the CLI's supported non-interactive method.
Then query the same source from workspace B.

Expected result:
- Workspace A can query the source.
- Workspace B cannot see workspace A's source or credentials.

### Isolation test

1. Add a distinct source or token to workspace A.
2. Run the same query in workspace B.
3. Confirm workspace B returns no data or an authentication error.
4. Remove workspace A.
5. Confirm workspace B still works.

### Non-interactive provisioning

Document the exact mechanism:
- Environment variable.
- Standard input.
- Configuration file with mode 0600.
- OS keyring.

Confirm a fresh process can use the credential without an interactive prompt.
Check that the token is not visible in `ps` output during provisioning.

## Results

| Check | Observed | Pass |
|---|---|---|
| Coral runs on Ubuntu Arm | | |
| Runs as a non-root user | | |
| Credentials usable without a GUI keyring | | |
| Two workspaces can be created | | |
| Workspace A cannot read workspace B | | |
| Non-interactive provisioning works | | |
| Token never appears in `ps` | | |
| Workspace deletion is isolated | | |
| Installation is reproducible | | |

## Decision rule

Use Coral only if every row above passes.
If any row fails, implement direct Intercom, Sentry, and GitHub adapters and keep Coral for the owner demo.

## Cleanup

```bash
coral --workspace nexus-a source remove <source> 2>/dev/null || true
coral --workspace nexus-b source remove <source> 2>/dev/null || true
```

Revoke every test token in the provider console.

## Sources

- Local Coral setup notes in the operator environment, not tracked on `main`.
- [Coral client implementation](../../../coral/client.py)
