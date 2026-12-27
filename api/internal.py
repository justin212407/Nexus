"""Internal endpoints for reverse proxy integration (Caddy on-demand TLS)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from config import settings
from db.control import DATABASE_OPERATIONAL_ERRORS
from security.hosts import normalize_host
from tenants.service import USABLE_TENANT_STATUSES, resolve_tenant_for_host

router = APIRouter(prefix="/internal", tags=["internal"])


def _platform_allowed_domains() -> frozenset[str]:
    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    if not base_domain:
        return frozenset()
    admin_subdomain = (
        (settings.ADMIN_SUBDOMAIN or "admin").strip().lower().rstrip(".") or "admin"
    )
    return frozenset(
        {
            base_domain,
            f"www.{base_domain}",
            f"{admin_subdomain}.{base_domain}",
        }
    )


@router.get("/caddy/allow")
def caddy_allow_domain(domain: str | None = Query(default=None)):
    """Approve on-demand TLS issuance only for known platform or usable tenant hosts."""
    if not domain or any(ch.isspace() or ch in "/\\?" for ch in domain.strip()):
        raise HTTPException(status_code=404, detail="Domain not allowed")

    normalized = normalize_host(domain)
    if not normalized:
        raise HTTPException(status_code=404, detail="Domain not allowed")

    if normalized in _platform_allowed_domains():
        return {"allowed": True, "domain": normalized, "kind": "platform"}

    try:
        tenant = resolve_tenant_for_host(normalized)
    except DATABASE_OPERATIONAL_ERRORS:
        tenant = None

    if tenant is not None and tenant.status in USABLE_TENANT_STATUSES:
        return {"allowed": True, "domain": normalized, "kind": "tenant"}

    raise HTTPException(status_code=404, detail="Domain not allowed")
