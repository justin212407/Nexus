# Phase 0 feasibility

## Goal

Prove that the strict $0 production stack works before deployment code depends on it.

Exit criteria:
- A public HTTPS hello-world page runs on Oracle.
- A wildcard tenant host reaches the same service.
- Email verification sends to a real inbox.
- Coral either passes the per-tenant Linux ARM test or the project records the decision to use direct adapters.
- The monthly recurring cost remains $0.

## Status

Documentation and local hardening are complete.
Live account and host validation are pending because they require the account owner.

## Verified from documentation and browser

| Item | Finding | Source |
|---|---|---|
| Oracle Arm Always Free | 1,500 OCPU hours and 9,000 GB hours per month, described as 12 GB usable across one or two VMs | Oracle free tier page and docs |
| Oracle block storage | 200 GB total Always Free | Oracle docs |
| Oracle egress | 10 TB per month Always Free | Oracle docs |
| Oracle idle reclaim | CPU, network, and memory below 20 percent over seven days can trigger reclaim | Oracle docs |
| Oracle card | Card verification is required even for Always Free | Oracle FAQ |
| Render Free | Sleeps after 15 minutes without inbound traffic | Render docs |
| Koyeb Free | One small service that scales to zero after about an hour idle | Koyeb docs |
| Cloudflare wildcard DNS | Wildcard records are supported | Cloudflare docs |
| Cloudflare Universal SSL | Covers the apex and first-level subdomains, not deeper levels | Cloudflare docs |
| Cloudflare R2 | 10 GB storage, 1M Class A, 10M Class B, no egress fee | Cloudflare R2 pricing |
| EU.org | Free domains, small commercial sites accepted only as a last resort, approval can take time | EU.org policy |
| Coral | SQL 0.15.4 is pinned and credentials are in the macOS Keychain | Repository setup notes |
| OpenRouter free | About 50 requests per day on the free route | OpenRouter and community comparisons |
| Brevo free | About 300 sends per day | Brevo pricing |

## Checklist

### 1. Oracle account and instance

- [ ] Create the account in the intended home region.
- [ ] Complete card verification.
- [ ] Create an Ampere A1 instance with Ubuntu 24.04.
- [ ] Confirm the instance shape and memory.
- [ ] Attach a block volume and mount it at `/srv/nexus`.

Useful checks:

```bash
uname -a
free -h
df -h /srv/nexus
```

### 2. Host bootstrap

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg ufw fail2ban unattended-upgrades
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

Install Docker from Docker's official repository, not a convenience script from an untrusted mirror.
Verify the Docker repository signing key before use.

```bash
docker --version
docker compose version
```

### 3. Caddy hello world

Run a temporary Caddy container with a minimal `Caddyfile`:

```
https://base.example {
  respond "nexus phase 0 ok" 200
}
```

Checks:

```bash
curl -I https://base.example
curl -I https://test.base.example
```

The wildcard DNS record must point to the VM before the tenant host check.

### 4. DNS and TLS

- [ ] Create an A or AAAA record for the apex.
- [ ] Create a wildcard A or AAAA record for `*.base`.
- [ ] Confirm the record with `dig`.
- [ ] Confirm Caddy can issue a certificate for the apex and a tenant host.
- [ ] Confirm an unknown host does not receive a certificate.

```bash
dig +short base.example
dig +short test.base.example
```

If Cloudflare proxies the records, confirm the origin certificate path and Full (strict) mode.
If Cloudflare does not host the zone, use DNS-only records and Caddy HTTP-01 with on-demand TLS.

### 5. Email

- [ ] Create a Brevo or Resend account.
- [ ] Verify the base domain.
- [ ] Add SPF, DKIM, and DMARC records.
- [ ] Send a test verification email to a real inbox.
- [ ] Check the spam score and headers.

Use an environment variable for the API key.
Never put the key in a shell history or the repository.

```bash
curl --request POST \
  --url https://api.brevo.com/v3/smtp/email \
  --header "api-key: $BREVO_API_KEY" \
  --header "content-type: application/json" \
  --data '{"sender":{"email":"noreply@base.example"},"to":[{"email":"test@example.com"}],"subject":"Nexus test","htmlContent":"<p>Phase 0 email test</p>"}'
```

### 6. Coral decision gate

Follow `runbooks/coral-linux-spike.md`.
Do not install Coral from an unverified script.
Record the exact version, checksum, credential location, and workspace behavior.

## Decision matrix

| Area | Pass condition | Fallback |
|---|---|---|
| Oracle | Instance runs for seven days without reclaim and serves HTTPS | Mac plus named tunnel for staging only |
| Domain | Apex and wildcard resolve, TLS issues | Company custom domains and a single apex host |
| Email | Verification arrives and passes authentication | Manual verification for pilots |
| Coral | Two isolated workspaces work non-interactively on Linux ARM | Direct Intercom, Sentry, and GitHub adapters |
| Cost | No metered charges appear | Stop and revise the design |

## Cost table

| Resource | Free allowance | Expected use |
|---|---|---|
| Oracle A1 | 2 OCPU, 12 GB | One application VM |
| Oracle block | 200 GB | Boot plus data volume |
| Oracle egress | 10 TB per month | Small |
| Cloudflare DNS and TLS | Free | DNS and optional proxy |
| Cloudflare R2 | 10 GB | Backups |
| Brevo | About 300 sends per day | Verification and reset |
| OpenRouter | About 50 requests per day per company key | Depends on company usage |
| EU.org | Free | Base domain |

## Stop conditions

Stop and revise the plan if:
- Oracle requires a paid resource or shows a charge.
- The domain cannot delegate DNS or issue wildcard records.
- Email cannot pass SPF, DKIM, and DMARC.
- Coral cannot isolate workspaces and direct adapters are not feasible in the schedule.
- The deployment needs a paid service to meet the security baseline.

## What still requires the user

- Oracle identity and card verification.
- Domain registration and nameserver changes.
- Cloudflare account access.
- Email sender account and DNS changes.
- Any OTP or CAPTCHA during signup.

## Sources

- [Oracle Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- [Oracle 2026 A1 limit change](https://www.infoq.com/news/2026/07/oracle-cloud-free-tier-limits/)
- [Render free tier](https://render.com/docs/free)
- [Koyeb free tier](https://www.koyeb.com/docs/compare/render-vs-koyeb)
- [Cloudflare wildcard DNS](https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/)
- [Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/)
- [EU.org policy](https://nic.eu.org/policy.html)
- [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)
- [Brevo pricing](https://www.brevo.com/pricing/)
- [OpenRouter free LLM APIs](https://openrouter.ai/blog/tutorials/free-llm-apis-compared/)
