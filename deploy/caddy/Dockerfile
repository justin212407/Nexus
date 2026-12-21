# syntax=docker/dockerfile:1.7

# ---------------------------------------------------------------------------
# Stage 1: Build the Vite/React frontend static bundle
# ---------------------------------------------------------------------------
FROM node:22-slim AS frontend-builder

WORKDIR /app/frontend

COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 2: Caddy edge reverse proxy + static SPA server
# Baking frontend/dist into the Caddy image ensures every `docker compose build`
# ships fresh static assets with zero stale named-volume drift.
# ---------------------------------------------------------------------------
FROM caddy:2.8-alpine AS caddy

COPY --from=frontend-builder /app/frontend/dist /srv/frontend
COPY Caddyfile /etc/caddy/Caddyfile

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://127.0.0.1:2019/config/ >/dev/null 2>&1 || exit 1
