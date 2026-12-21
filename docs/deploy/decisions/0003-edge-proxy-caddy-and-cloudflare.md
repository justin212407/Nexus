# 0003: Caddy edge with Cloudflare DNS

## Status

Accepted.

## Date

2026-12-19

## Context

The backend does not serve the SPA today.
The frontend uses relative API paths, so production needs one origin for the SPA, API, SSE, and webhooks.
SSE requires unbuffered proxying.
Tenant subdomains and custom domains need TLS.
The edge must be free and reproducible.

## Decision

Use Caddy as the edge proxy and static file server.
Use Cloudflare for DNS and an optional free proxy.
Serve the frontend and API from the same origin.
Use a wildcard DNS record for tenant subdomains.
Use Caddy on-demand TLS with an `ask` endpoint for tenant and custom domains.
Disable proxy buffering for `/stream`.
Terminate TLS at Caddy when Cloudflare is not proxying, or use a Cloudflare origin certificate when it is.

## Consequences

- Caddy handles certificates automatically and stores them in a persistent volume.
- One origin removes CORS complexity and protects cookies from cross-site requests.
- SSE works when buffering is disabled.
- On-demand TLS requires an application endpoint that returns 200 only for active hosts.
- Caddy must be configured to trust forwarded headers from Cloudflare or another proxy.

## Alternatives considered

| Option | Trade-off |
|---|---|
| Nginx | Mature, but more manual TLS and configuration |
| Traefik | Strong Docker integration, but more moving parts |
| Vercel or Netlify edge | Violates the long-running process requirement |
| FastAPI serving the SPA | Adds application work and couples static assets to the API |
| Cloudflare Tunnel only | Good for the Mac staging path, weak for a VPS with multiple dynamic hosts |

## Validation

- [ ] `caddy validate` passes.
- [ ] Apex and `www` serve the SPA over HTTPS.
- [ ] A tenant subdomain reaches the API and SSE.
- [ ] Unknown hosts are rejected by the Caddy `ask` endpoint before certificate issuance.
- [ ] An HTTP 404 is verified separately on a host that already has a certificate or over plain HTTP.
- [ ] `/stream` receives events without proxy buffering.
- [ ] Security headers are present on HTML and API responses.

## Sources

- [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)
- [Caddy on-demand TLS](https://caddyserver.com/docs/caddyfile/directives/tls)
- [Caddy reverse proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)
- [Cloudflare wildcard DNS records](https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/)
