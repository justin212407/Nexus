# 0002: Domain and TLS strategy under strict $0

## Status

Accepted for Phase 0 validation.

## Date

2026-12-19

## Context

Companies need a real hostname.
A paid domain is the simplest way to look legitimate, but strict $0 excludes it.
Free base domains exist, but they have policy, approval, reputation, and feature limits.
Companies may already own a domain and prefer to use it.

## Decision

Use a strict $0 base domain from EU.org or the GitHub Student Pack.
Make the base domain a single configuration value so it can be replaced later.
Support company-owned custom domains from day one.
Use Caddy on-demand TLS with an allow endpoint for tenant subdomains and verified custom domains.
If Cloudflare can host the zone, use Cloudflare DNS and its free proxy.
If it cannot, use the registrar or EU.org DNS directly.

## Consequences

- The operator pays nothing for the base domain.
- EU.org approval can take time and accepts small commercial sites only as a last resort.
- A free base domain may be filtered by enterprise security tools and may have weak email reputation.
- Company custom domains provide the most legitimate hostname and cost the operator nothing.
- On-demand TLS issues one certificate per host and is limited by Let's Encrypt rate limits.
- A free wildcard certificate through a DNS challenge requires a DNS API token, which EU.org does not provide.
- Cloudflare Universal SSL covers the apex and first-level subdomains, not second-level names.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Paid .com domain | Best legitimacy, but not strict $0 |
| EU.org domain | Free, full DNS control, slow approval, commercial-use caveat |
| GitHub Student Pack | Free for one year, requires student eligibility, paid renewal |
| is-a.dev | Personal-project oriented, not designed for customer subdomains |
| DuckDNS or FreeDNS | Weak brand and limited delegation |
| Company-owned custom domains only | Best legitimacy, but every company must own a domain |

## Validation

- [ ] Register the chosen base domain.
- [ ] Confirm delegation to Cloudflare or direct DNS control.
- [ ] Create a wildcard record for the base domain.
- [ ] Confirm Caddy can issue a certificate for the apex, `www`, `admin`, and a test tenant host.
- [ ] Confirm an unknown host does not receive a certificate.
- [ ] Add SPF, DKIM, and DMARC records for the email sender.
- [ ] Verify a custom domain with a TXT record and issue its certificate.

## Risks

- EU.org approval may be delayed or rejected.
- Free domain reputation can hurt signup email deliverability.
- Let's Encrypt rate limits can block a large burst of new subdomains.
- DNS provider APIs may not support wildcard automation.

## Sources

- [EU.org policy](https://nic.eu.org/policy.html)
- [EU.org DNS information](https://nic.eu.org/info.html)
- [Namecheap GitHub Student domain](https://nc.me/landing/github)
- [Cloudflare wildcard DNS records](https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/)
- [Cloudflare free plan](https://www.cloudflare.com/plans/free/)
- [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)
