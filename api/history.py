"""Dashboard history, stats, and shared dashboard authentication dependencies."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from auth.dependencies import require_csrf, require_session
from auth.sessions import AuthenticatedSession
from config import settings
from db.ops import get_avg_confidence, get_recent_briefs, get_stats

router = APIRouter()


def dashboard_auth_required() -> bool:
    """Return True when dashboard endpoints must require an authenticated session."""
    return bool(
        settings.PRODUCTION_MODE
        or settings.BASE_DOMAIN.strip()
        or settings.SINGLE_HOST_MODE
    )


def require_dashboard_session(request: Request) -> AuthenticatedSession | None:
    """Require a host-bound tenant session in production/multi-tenant mode.

    In local single-tenant mode (no BASE_DOMAIN and not PRODUCTION_MODE),
    unauthenticated demo/dev access is permitted, while any provided session
    cookie is still strictly validated.
    """
    if dashboard_auth_required():
        return require_session(request)

    if request.cookies.get(settings.SESSION_COOKIE_NAME):
        return require_session(request)

    return None


def require_dashboard_csrf(request: Request) -> AuthenticatedSession | None:
    """Require session + CSRF on dashboard mutations in production/multi-tenant mode."""
    session = require_dashboard_session(request)
    if session is not None:
        return require_csrf(request, session=session)
    return None


@router.get("/history")
def get_history(
    limit: int = 20,
    _session: AuthenticatedSession | None = Depends(require_dashboard_session),
):
    return get_recent_briefs(limit=limit)


@router.get("/stats")
def get_stats_endpoint(
    _session: AuthenticatedSession | None = Depends(require_dashboard_session),
):
    """Return metrics for dashboard display."""
    root_cause_stats = get_stats("root_cause")
    service_stats = get_stats("affected_service")
    severity_stats = get_stats("severity")

    # Calculate totals
    total_incidents = sum(root_cause_stats.values())

    # Get top affected service
    top_service = (
        max(service_stats.items(), key=lambda x: x[1])[0]
        if service_stats
        else "unknown"
    )

    return {
        "total_incidents": total_incidents,
        "classification_breakdown": root_cause_stats,
        "severity_breakdown": severity_stats,
        "top_service": top_service,
        "avg_confidence_pct": get_avg_confidence(),
    }
