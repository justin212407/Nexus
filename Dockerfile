# syntax=docker/dockerfile:1.7

# ---------------------------------------------------------------------------
# Stage 1: Build Python 3.12 virtualenv using uv and stage clean runtime files
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS python-builder

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Install locked dependencies first for build layer caching.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy application source and strip non-runtime directories before copying
# into the minimal final image so new Python packages (e.g. security/,
# tenants/, migrations/) are picked up automatically without image bloat.
COPY . /app
RUN rm -rf \
        /app/frontend \
        /app/deploy \
        /app/docs \
        /app/tests \
        /app/plans \
        /app/specs \
        /app/scripts \
        /app/.github \
        /app/Dockerfile \
        /app/docker-compose.yml \
        /app/Caddyfile \
        /app/.dockerignore \
        /app/*.md

# ---------------------------------------------------------------------------
# Stage 2 (default): Production Python 3.12 API image (non-root, 1 worker)
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS api

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

RUN groupadd --gid 10001 --system nexus \
    && useradd --uid 10001 --gid 10001 --system --no-create-home --shell /sbin/nologin nexus \
    && mkdir -p /app /data/control /data/tenants /data/logs /run/secrets \
    && chown -R nexus:nexus /app /data /run/secrets

WORKDIR /app

COPY --from=python-builder --chown=nexus:nexus /app /app

USER nexus

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; port = os.environ.get('PORT') or '8000'; urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"]

# Single uvicorn worker is mandatory per ADR 0008 (in-process SSE subscribers
# and durable job runner share one process). Use exec so uvicorn is PID 1 and
# receives SIGTERM directly on Render and Docker Compose.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}\""]
