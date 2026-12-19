# 0001: Host on Oracle Cloud Always Free

## Status

Accepted for Phase 0 validation.

## Date

2026-12-19

## Context

Nexus needs a long-running process with persistent local disk.
It receives webhooks, runs multi-second analysis jobs, streams SSE, uses SQLite with WAL, and currently shells out to Coral.
Serverless platforms and free tiers that sleep break at least one of these requirements.
The recurring budget is $0.

## Decision

Use an Oracle Cloud Always Free Ampere A1 instance as the production host.
Use Ubuntu 24.04, Docker Compose, Caddy, and Cloudflare DNS.
Keep the existing Mac plus Cloudflare Tunnel as a staging and demo environment, not as the company-facing production host.

## Consequences

- The deployment gets a real 24/7 Linux host with a persistent disk and public HTTPS.
- Oracle currently provides 2 OCPU and 12 GB of Arm memory, 200 GB of block storage, and 10 TB of monthly egress under Always Free.
- Oracle requires card verification even for Always Free resources.
- Always Free capacity can be unavailable in the home region.
- Oracle may reclaim instances that stay below 20 percent CPU, network, and memory utilization over seven days.
- Oracle offers no SLA.
- The Mac remains useful for Coral and macOS Keychain experiments, but it is not a credible company-facing production host.

## Alternatives considered

| Option | Why it was rejected or deferred |
|---|---|
| Vercel or Netlify Functions | Request-scoped execution, ephemeral disk, and execution limits conflict with webhooks, SQLite, and SSE |
| Render Free | Sleeps after 15 minutes without inbound traffic, which breaks webhook latency and SSE |
| Koyeb Free | One small service that scales to zero after about an hour idle |
| Railway | No meaningful permanent free tier |
| Fly.io | Free allowances have changed repeatedly and require payment details |
| AWS or Azure free tier | Time-limited trial, not always free |
| Google Cloud e2-micro | Always free but only 1 GB RAM and 1 GB egress in limited US regions |
| Paid VPS | Reliable, but violates strict $0 |
| Mac plus Cloudflare Tunnel | Zero cost and already running, but depends on home internet and a powered Mac |

## Validation

- [ ] Create the Oracle account and confirm the home region.
- [ ] Create an A1 instance with Ubuntu 24.04.
- [ ] Attach and mount the block volume at the application data path.
- [ ] Install Docker, Compose, Caddy, UFW, fail2ban, and unattended-upgrades.
- [ ] Serve a hello-world page over HTTPS on the base domain.
- [ ] Observe the instance for seven days and confirm it stays above idle thresholds.
- [ ] Record whether the account is Free Tier only or Pay As You Go within Always Free limits.

## Risks

- Oracle can change Always Free limits without notice.
- Idle reclamation can remove the instance.
- Free capacity may require retrying another availability domain or waiting.
- A single VM is a single point of failure.

## Mitigations

- Keep encrypted backups outside the VM.
- Keep the bootstrap script and environment file reproducible.
- Monitor disk, CPU, memory, and uptime.
- Rebuild quickly from the documented runbook.
- Move to a paid host only if the strict $0 requirement changes.

## Sources

- [Oracle Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- [InfoQ: Oracle halves Always Free Ampere A1 limits](https://www.infoq.com/news/2026/07/oracle-cloud-free-tier-limits/)
- [Render free tier documentation](https://render.com/docs/free)
- [Koyeb free tier comparison](https://www.koyeb.com/docs/compare/render-vs-koyeb)
