from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.actions import router as actions_router
from api.admin import router as admin_router
from api.auth import router as auth_router
from api.demo import router as demo_router
from api.history import router as history_router
from api.internal import router as internal_router
from api.onboarding import router as onboarding_router
from api.stream import router as stream_router
from api.tenant import router as tenant_router
from api.webhook import router as webhook_router
from config import settings
from db.session import init_db
from security import health as readiness
from security.hosts import allowed_host_patterns
from security.logging import configure_logging
from security.middleware import (
    HostAllowlistMiddleware,
    MaxBodySizeMiddleware,
    RateLimitMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from security.rate_limit import SlidingWindowLimiter
from tenants.middleware import TenantContextMiddleware


def _cors_origins() -> list[str]:
    origins = [
        value.strip()
        for value in settings.CORS_ALLOW_ORIGINS.split(",")
        if value.strip()
    ]
    if "*" in origins:
        raise ValueError("CORS_ALLOW_ORIGINS must not contain '*'")
    return origins


def create_app() -> FastAPI:
    docs_enabled = settings.DOCS_ENABLED and not settings.PRODUCTION_MODE

    app = FastAPI(
        title="NEXUS",
        version="1.0.0",
        description="Customer Escalation Intelligence Agent - Built on Coral Protocol",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    configure_logging()

    if settings.PRODUCTION_MODE and "*" in allowed_host_patterns():
        raise ValueError(
            "ALLOWED_HOSTS must not contain '*' when PRODUCTION_MODE is enabled"
        )

    general_limiter = SlidingWindowLimiter(settings.RATE_LIMIT_PER_MINUTE)
    webhook_limiter = SlidingWindowLimiter(settings.WEBHOOK_RATE_LIMIT_PER_MINUTE)

    app.add_middleware(TenantContextMiddleware)
    app.add_middleware(MaxBodySizeMiddleware)
    app.add_middleware(
        RateLimitMiddleware,
        general_limiter=general_limiter,
        webhook_limiter=webhook_limiter,
    )
    app.add_middleware(HostAllowlistMiddleware)
    app.add_middleware(RequestContextMiddleware)

    origins = _cors_origins()
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Content-Type",
                "X-CSRF-Token",
                "X-Hub-Signature",
                "X-Hub-Signature-256",
                "X-Request-ID",
            ],
        )

    # Added last so it wraps every early-return middleware and response.
    app.add_middleware(SecurityHeadersMiddleware)

    app.include_router(internal_router)
    app.include_router(admin_router)
    app.include_router(auth_router)
    app.include_router(onboarding_router)
    app.include_router(tenant_router)
    app.include_router(webhook_router)
    app.include_router(history_router)
    app.include_router(stream_router)
    app.include_router(actions_router)
    app.include_router(demo_router)

    @app.on_event("startup")
    async def startup():
        """Initialise SQLite on every startup. CREATE TABLE IF NOT EXISTS is idempotent."""
        init_db()

    @app.get("/health")
    async def health():
        """
        Liveness check. Returns mode so the dashboard can show
        DEMO / LIVE without reading env vars on the client.
        """
        return {
            "status": "ok",
            "mode": "demo" if settings.DEMO_MODE else "live",
            "version": "1.0.0",
        }

    @app.get("/ready")
    async def ready():
        """Readiness check for the database, data directory, and disk space."""
        database_ok, database_detail = readiness.check_database()
        directory_ok, directory_detail = readiness.check_data_directory()
        disk_ok, disk_detail = readiness.check_disk_space()

        checks = {
            "database": {"ok": database_ok, "detail": database_detail},
            "data_directory": {"ok": directory_ok, "detail": directory_detail},
            "disk_space": {"ok": disk_ok, "detail": disk_detail},
            "worker": {"ok": True, "detail": "inline"},
        }
        is_ready = all(check["ok"] for check in checks.values())

        return JSONResponse(
            status_code=200 if is_ready else 503,
            content={
                "status": "ready" if is_ready else "not_ready",
                "checks": checks,
            },
        )

    return app


app = create_app()
