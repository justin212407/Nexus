# NEXUS Zero-Cost Cloud Deployment Runbook (Vercel + Render + Neon)

This runbook walks through deploying NEXUS publicly at $0 recurring cost with zero credit card verification using Neon Free PostgreSQL, Render Free Docker hosting, and Vercel Free frontend hosting with same-origin API proxying.
It implements [ADR 0013](../decisions/0013-vercel-render-neon-zero-cost-deployment.md) and supplements the Oracle Cloud Always Free runbook in [deployment.md](deployment.md).

## Architecture overview

```
Browser / Intercom webhook
  |
  v
Vercel Free (https://YOUR_VERCEL_APP.vercel.app)
  - Serves the built Vite React SPA
  - Enforces HSTS, CSP, X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy
  - Same-origin rewrites forward API, /stream SSE, and /webhook/* to Render
  |
  v
Render Free (https://YOUR_RENDER_APP.onrender.com)
  - Runs Dockerfile (Python 3.12, single uvicorn worker --workers 1)
  - SINGLE_HOST_MODE=true, PRODUCTION_MODE=true, DOCS_ENABLED=false
  - Handles auth, sessions, tenant routing, durable jobs, and SSE
  |
  v
Neon Free PostgreSQL (CONTROL_DATABASE_URL with sslmode=require)
  - Stores control tables and isolated per-tenant PostgreSQL schemas
  - Survives Render redeploys and 15-minute idle sleep restarts
```

## Prerequisites

- A GitHub account with a fork or clone of this repository.
- Free accounts on [Neon](https://neon.tech), [Render](https://render.com), and [Vercel](https://vercel.com).
- `openssl` and `curl` available locally for key generation and smoke checks.
- Optional for live signup emails: a free [Brevo](https://www.brevo.com) or [Resend](https://resend.com) account with a verified sender email.

## Step 1: Create a Neon Free PostgreSQL database

1. Sign in to the Neon Console and create a new project on the Free plan in the region closest to your Render service (for example, `aws-us-east-2` or `aws-us-east-1`).
2. Open the project **Connection Details** panel and select the default database (`neondb`).
3. Copy the PostgreSQL connection URI and verify that it uses `postgresql://` and ends with `sslmode=require` (either the pooled `-pooler` endpoint or the direct endpoint works for single-worker NEXUS; the pooled endpoint is recommended when connections restart frequently after cold starts):

```text
postgresql://<user>:<password>@ep-<endpoint>-pooler.<region>.aws.neon.tech/neondb?sslmode=require
```

4. Keep this URI handy for Step 3 as `CONTROL_DATABASE_URL`.
   You do not need to set `DATABASE_URL` separately because tenant sessions automatically use per-tenant PostgreSQL schemas inside `CONTROL_DATABASE_URL`.

## Step 2: Generate `NEXUS_MASTER_KEY`

Generate a cryptographically random 32-byte encryption master key locally:

```bash
openssl rand -hex 32
```

This outputs a 64-character hexadecimal string used for AES-256-GCM encryption of per-tenant Intercom, Sentry, GitHub, and LLM credentials.

> [!IMPORTANT]
> Save the generated `NEXUS_MASTER_KEY` in an offline password manager right away and never commit it to git.
> If you lose this key, previously encrypted tenant credentials in Neon cannot be decrypted.

## Step 3: Deploy the backend via Render Blueprint (`render.yaml`)

1. Sign in to the Render Dashboard and click **New +** -> **Blueprint**.
2. Connect your GitHub repository and select the branch containing `render.yaml`.
3. Render reads `render.yaml`, creates the `nexus-api` Docker web service on the `free` plan, and prompts for all `sync: false` environment variables.
4. Populate the initial values using `.env.cloud.example` as a reference:
   - `CONTROL_DATABASE_URL`: paste your Neon PostgreSQL URI from Step 1.
   - `NEXUS_MASTER_KEY`: paste the 64-char hex key from Step 2.
   - `APP_PUBLIC_URL`: temporarily enter `https://nexus-api.onrender.com` (you will replace this with your real Vercel URL in Step 5).
   - `ALLOWED_HOSTS`: temporarily enter your Render service hostname (for example `nexus-api.onrender.com`; you will add your Vercel hostname in Step 5).
   - `EMAIL_FROM`: your verified sender email (for example `noreply@yourdomain.com`).
   - `BREVO_API_KEY`: your Brevo API key (or leave blank and change `EMAIL_PROVIDER` to `none` during an initial dry run).
   - `CORS_ALLOW_ORIGINS`: leave empty because Vercel proxies API requests on the same origin.
   - `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY`: leave empty while `TURNSTILE_ENABLED=false`.
5. Click **Apply** and wait for the Docker build and initial health check (`/health`) to succeed.
6. Record the exact Render service hostname assigned to your deployment (for example `https://nexus-api-xxxx.onrender.com`).

## Step 4: Configure `frontend/vercel.json` and deploy to Vercel

Vercel serves the Vite SPA and proxies all backend API paths to Render on the same origin so host-only `__Secure-nexus_session` cookies, CSRF protection, and strict CSP work without wildcard CORS.

1. In `frontend/vercel.json`, replace every occurrence of `https://YOUR_RENDER_SERVICE.onrender.com` with your actual Render backend URL from Step 3 (for example `https://nexus-api-xxxx.onrender.com`).
   Keep the SPA catch-all rule (`{"source": "/(.*)", "destination": "/index.html"}`) as the very last entry in `rewrites`, and keep `/onboarding` and `/admin` out of the proxy list so browser refreshes on those pages load the SPA cleanly.
2. Commit and push the updated `frontend/vercel.json` to your deployment branch.
3. Sign in to the Vercel Dashboard and click **Add New...** -> **Project**.
4. Import your GitHub repository and set **Root Directory** to `frontend`.
5. Confirm Vercel detects the settings from `frontend/vercel.json`:
   - **Framework Preset**: `Vite`
   - **Build Command**: `npm run build`
   - **Output Directory**: `dist`
6. Click **Deploy** and wait for the production deployment to finish.
7. Record your assigned Vercel URL (for example `https://nexus-app.vercel.app`).

## Step 5: Finalize `APP_PUBLIC_URL` and `ALLOWED_HOSTS` on Render

1. Return to the Render Dashboard -> `nexus-api` -> **Environment**.
2. Update these two variables using your real hostnames (without trailing slashes):
   - `APP_PUBLIC_URL`: `https://<your-vercel-app>.vercel.app`
   - `ALLOWED_HOSTS`: `<your-vercel-app>.vercel.app,<your-render-service>.onrender.com`
3. Save changes so Render restarts the container with the final host allowlist.
4. Verify liveness and readiness through both Render directly and the Vercel same-origin proxy:

```bash
curl -fsS https://<your-render-service>.onrender.com/health
curl -fsS https://<your-vercel-app>.vercel.app/health
curl -fsS https://<your-vercel-app>.vercel.app/ready
```

`/health` should return `{"status":"ok","mode":"live","version":"1.0.0"}`, and `/ready` should return HTTP 200 with `"status":"ready"` and `"ok":true` for database and worker checks.

## Step 6: Configure transactional email and Intercom webhooks

### Transactional email (Brevo or Resend)

- **Brevo (default in `render.yaml`)**: set `EMAIL_PROVIDER=brevo`, `EMAIL_FROM=<verified-sender>`, and `BREVO_API_KEY=<your-brevo-key>` in Render Environment.
- **Resend (alternative)**: set `EMAIL_PROVIDER=resend`, `EMAIL_FROM=<verified-sender>`, and add `RESEND_API_KEY=<your-resend-key>` in Render Environment.
- **Initial dry run without an email provider**: set `EMAIL_PROVIDER=none` temporarily while testing health checks and non-email flows, then switch back to `brevo` or `resend` before onboarding real users.

### Intercom per-tenant webhook URL

Because `SINGLE_HOST_MODE=true` routes webhooks by tenant slug instead of subdomain, configure each tenant's Intercom webhook endpoint to point at the Vercel origin using its workspace slug:

```text
https://<your-vercel-app>.vercel.app/webhook/intercom/<tenant_slug>
```

Enter the matching Intercom webhook signing secret inside the tenant's **Onboarding** or **Settings** screen in NEXUS so incoming webhook HMAC signatures validate cleanly.

## Step 7: End-to-end smoke checklist

Run through every check below after the first deployment:

- [ ] `GET https://<your-vercel-app>.vercel.app/health` returns HTTP 200 JSON (`"mode":"live"`).
- [ ] `GET https://<your-vercel-app>.vercel.app/ready` returns HTTP 200 JSON (`"status":"ready"`).
- [ ] `GET https://<your-vercel-app>.vercel.app/docs` does not expose OpenAPI docs (`DOCS_ENABLED=false`).
- [ ] `GET https://<your-vercel-app>.vercel.app/internal/caddy/allow` is not proxied to the backend API.
- [ ] Direct browser navigation and hard refresh work on SPA routes: `/`, `/login`, `/signup`, `/onboarding`, `/settings`, `/admin`, `/terms`, `/privacy`, and `/status`.
- [ ] Response headers on `https://<your-vercel-app>.vercel.app/` include `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, and `Content-Security-Policy`.
- [ ] Workspace signup, email verification, sign in, and session persistence across page refresh succeed with the `__Secure-nexus_session` cookie set on the Vercel origin.
- [ ] `/stream` SSE connects cleanly from the authenticated dashboard and receives live events.
- [ ] A signed test webhook sent to `POST https://<your-vercel-app>.vercel.app/webhook/intercom/<tenant_slug>` returns HTTP 202 (and an invalid signature returns HTTP 401).

## Cold-start behavior on Render Free

- Render Free puts the `nexus-api` web service to sleep after 15 minutes with no inbound HTTP traffic.
- The first request after sleep takes roughly 30 to 50 seconds while Render boots the container and runs database startup checks.
- Active browser tabs automatically reconnect `/stream` SSE once the backend wakes up, and the dashboard refreshes ticket history on reconnect.
- If Intercom delivers a webhook while Render is asleep and hits a client timeout, Intercom retries delivery automatically after the container is awake.
- All tenant records, sessions, encrypted secrets, and tickets remain safely stored in Neon Free PostgreSQL across sleep cycles and redeploys.

## Zero-migration upgrade path to always-on compute

When pilot traffic outgrows Render Free cold starts or Vercel Hobby limits, you can move to always-on compute without migrating database schemas or changing application code:

1. **Fastest paid upgrade (Render Starter, $7/month)**: change `plan: free` to `plan: starter` in `render.yaml` (or switch the plan in the Render Dashboard).
   Your Neon database, environment variables, and Vercel rewrites stay identical, and cold starts disappear immediately.
2. **Always-on $0 upgrade (Oracle Cloud Always Free)**: provision an Oracle Always Free VM following [deployment.md](deployment.md) and point `CONTROL_DATABASE_URL` at the exact same Neon PostgreSQL database (or migrate data using [postgres-migration.md](postgres-migration.md)).
   Once Caddy TLS is verified, point your custom domain DNS to the Oracle VM and retire the Render Free service.
