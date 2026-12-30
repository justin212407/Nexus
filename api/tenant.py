"""Public tenant branding config and authenticated custom domain TXT verification API."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import re
import secrets
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.stream import active_sse_connection_count
from auth.audit import record_audit_event
from auth.dependencies import AuthenticatedSession, require_csrf, require_session
from auth.email import build_tenant_base_url
from auth.rate_limit import get_client_ip
from auth.sessions import format_utc, utc_now
from config import settings
from db.control import get_control_session
from integrations.outbound import list_outbound_deliveries
from security.hosts import normalize_host
from tenants.context import get_current_tenant
from tenants.errors import TenantNotFoundError
from tenants.quotas import get_tenant_quota_limits, get_tenant_quota_usage
from tenants.secrets import get_tenant_provider_settings
from tenants.service import get_tenant_by_id

logger = logging.getLogger("nexus.tenant.api")

router = APIRouter(tags=["tenant"])

_TXT_RECORD_PREFIX = "_nexus-verify"
_TXT_TOKEN_KEY = "custom_domain_txt_token"
_DNS_TIMEOUT_SECONDS = 5.0
_MAX_DNS_RESPONSE_BYTES = 32_768
_DOH_URL = "https://cloudflare-dns.com/dns-query"
_DOMAIN_LABEL_PATTERN = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")

# Injectable hook for unit testing DNS TXT resolution without network calls.
# May be a sync or async callable taking (record_name: str) -> list[str].
dns_txt_resolver: Callable[[str], list[str] | Awaitable[list[str]]] | None = None


class CustomDomainRequest(BaseModel):
    custom_domain: str = Field(..., min_length=1, max_length=255)


class DnsLookupError(RuntimeError):
    """Raised when an external DNS TXT lookup fails."""


def _configured_base_domain() -> str:
    return settings.BASE_DOMAIN.strip().lower().rstrip(".")


def _configured_admin_host(base_domain: str) -> str:
    if not base_domain:
        return ""
    admin_sub = (
        (settings.ADMIN_SUBDOMAIN or "admin").strip().lower().rstrip(".") or "admin"
    )
    return f"{admin_sub}.{base_domain}"


def _build_public_config(
    request: Request,
    *,
    force_role: str | None = None,
) -> dict[str, Any]:
    """Build safe, unauthenticated host and tenant branding configuration."""
    base_domain = _configured_base_domain()
    single_host_mode = bool(settings.SINGLE_HOST_MODE and not base_domain)
    admin_host = _configured_admin_host(base_domain)
    multi_tenant = bool(base_domain or settings.PRODUCTION_MODE or single_host_mode)
    host = normalize_host(request.headers.get("host"))
    tenant_ctx = get_current_tenant()

    if force_role is not None:
        host_role = force_role
    elif single_host_mode:
        host_kind = getattr(request.state, "host_kind", None)
        if host_kind == "admin":
            host_role = "admin"
        elif tenant_ctx is not None:
            host_role = "tenant"
        else:
            host_role = "single_host"
    else:
        host_kind = getattr(request.state, "host_kind", None)
        if host_kind in ("admin", "apex", "tenant"):
            host_role = host_kind
        elif admin_host and host == admin_host:
            host_role = "admin"
        elif multi_tenant and base_domain and host in (base_domain, f"www.{base_domain}"):
            host_role = "apex"
        elif multi_tenant:
            host_role = "tenant"
        else:
            host_role = "local"

    tenant_payload: dict[str, Any] | None = None
    if host_role in ("tenant", "local"):
        if tenant_ctx is not None:
            record = get_tenant_by_id(tenant_ctx.tenant_id)
            if record is not None and record.status != "deleted":
                tenant_payload = {
                    "id": record.id,
                    "slug": record.slug,
                    "display_name": record.display_name,
                    "status": record.status,
                    "custom_domain": record.custom_domain,
                    "custom_domain_verified": record.custom_domain_verified,
                }
                if single_host_mode:
                    public_base = build_tenant_base_url(record.slug, request).rstrip("/")
                    tenant_payload["webhook_url"] = (
                        f"{public_base}/webhook/intercom/{record.slug}"
                    )

    return {
        "host_role": host_role,
        "host_kind": host_role,
        "single_host_mode": single_host_mode,
        "multi_tenant": multi_tenant,
        "production_mode": bool(settings.PRODUCTION_MODE),
        "demo_mode": bool(settings.DEMO_MODE),
        "signup_enabled": bool(settings.SIGNUP_ENABLED),
        "turnstile_enabled": bool(settings.TURNSTILE_ENABLED),
        "turnstile_site_key": settings.TURNSTILE_SITE_KEY or "",
        "base_domain": base_domain,
        "tenant": tenant_payload,
    }


def validate_custom_domain(raw_domain: str) -> str:
    """Validate and normalize a tenant custom domain hostname."""
    if not isinstance(raw_domain, str):
        raise HTTPException(status_code=400, detail="Custom domain must be a string")

    cleaned = raw_domain.strip().lower()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Custom domain is required")

    if any(ch.isspace() for ch in cleaned):
        raise HTTPException(
            status_code=400,
            detail="Custom domain must not contain whitespace",
        )
    if "://" in cleaned or "/" in cleaned or "?" in cleaned or "#" in cleaned or ":" in cleaned:
        raise HTTPException(
            status_code=400,
            detail="Enter a bare hostname without scheme, path, or port",
        )
    if "*" in cleaned:
        raise HTTPException(
            status_code=400,
            detail="Wildcard domains are not supported",
        )
    if cleaned.startswith(".") or cleaned.endswith(".") or ".." in cleaned:
        raise HTTPException(
            status_code=400,
            detail="Custom domain contains invalid dot placement",
        )
    if len(cleaned) > 253:
        raise HTTPException(
            status_code=400,
            detail="Custom domain exceeds maximum hostname length",
        )

    try:
        ipaddress.ip_address(cleaned.strip("[]"))
    except ValueError:
        pass
    else:
        raise HTTPException(
            status_code=400,
            detail="IP addresses cannot be used as custom domains",
        )

    labels = cleaned.split(".")
    if len(labels) < 2:
        raise HTTPException(
            status_code=400,
            detail="Custom domain must be a fully qualified domain name",
        )
    if cleaned == "localhost" or cleaned.endswith(".localhost"):
        raise HTTPException(
            status_code=400,
            detail="Localhost domains are not allowed",
        )
    if labels[-1].isdigit():
        raise HTTPException(
            status_code=400,
            detail="Custom domain must end with a valid top-level domain",
        )

    for label in labels:
        if not _DOMAIN_LABEL_PATTERN.fullmatch(label):
            raise HTTPException(
                status_code=400,
                detail="Custom domain contains invalid hostname labels",
            )

    base_domain = _configured_base_domain()
    if base_domain and (cleaned == base_domain or cleaned.endswith(f".{base_domain}")):
        raise HTTPException(
            status_code=400,
            detail="Custom domain cannot use the platform base domain",
        )

    return cleaned


def _parse_raw_settings_json(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _txt_record_name(custom_domain: str) -> str:
    return f"{_TXT_RECORD_PREFIX}.{custom_domain}"


def _derive_fallback_txt_token(
    tenant_id: str,
    custom_domain: str,
    created_at: str,
) -> str:
    """Deterministic fallback token if settings_json token was cleared by another writer.

    Never reads or exposes the master encryption key.
    """
    material = f"nexus-custom-domain-verify:v1:{tenant_id}:{custom_domain}:{created_at}".encode(
        "utf-8"
    )
    digest = hashlib.sha256(material).hexdigest()[:32]
    return f"nexus-verify={digest}"


def _expected_txt_token(
    *,
    tenant_id: str,
    custom_domain: str,
    raw_settings: dict[str, Any],
    created_at: str,
) -> str:
    stored = raw_settings.get(_TXT_TOKEN_KEY)
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    return _derive_fallback_txt_token(tenant_id, custom_domain, created_at)


def _format_custom_domain_response(
    *,
    custom_domain: str | None,
    verified: bool,
    txt_token: str | None,
    status: str | None = None,
) -> dict[str, Any]:
    base_domain = _configured_base_domain()
    cname_target = base_domain or "your-nexus-host"
    record_name = _txt_record_name(custom_domain) if custom_domain else None

    payload: dict[str, Any] = {
        "custom_domain": custom_domain,
        "custom_domain_verified": bool(custom_domain and verified),
        "txt_record_name": record_name,
        "txt_record_value": txt_token if custom_domain else None,
        "cname_target": base_domain or None,
        "instructions": (
            {
                "txt": {
                    "type": "TXT",
                    "host": record_name,
                    "value": txt_token,
                },
                "cname": {
                    "type": "CNAME",
                    "host": custom_domain,
                    "target": cname_target,
                },
            }
            if custom_domain
            else None
        ),
    }
    if status is not None:
        payload["status"] = status
    return payload


def _normalize_txt_value(raw_value: str) -> str:
    """Normalize a DNS TXT string, unwrapping DNS quote segments if present."""
    text = (raw_value or "").strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        parts = re.findall(r'"([^"]*)"', text)
        if parts:
            text = "".join(parts)
        else:
            text = text[1:-1]
    return text.strip()


async def _default_resolve_txt_records(record_name: str) -> list[str]:
    """Query DNS-over-HTTPS for TXT records with strict timeout and response bounds."""
    try:
        async with httpx.AsyncClient(
            timeout=_DNS_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as client:
            async with client.stream(
                "GET",
                _DOH_URL,
                params={"name": record_name, "type": "TXT"},
                headers={"Accept": "application/dns-json"},
            ) as response:
                if response.status_code != 200:
                    raise DnsLookupError(f"DNS lookup returned HTTP {response.status_code}")

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in response.aiter_bytes():
                    remaining = _MAX_DNS_RESPONSE_BYTES - total_bytes
                    if remaining <= 0:
                        raise DnsLookupError("DNS lookup response exceeded maximum size")
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        raise DnsLookupError("DNS lookup response exceeded maximum size")
                    chunks.append(chunk)
                    total_bytes += len(chunk)

                data = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    except DnsLookupError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise DnsLookupError(f"DNS lookup failed ({type(exc).__name__})") from exc

    if not isinstance(data, dict):
        return []
    answers = data.get("Answer")
    if not isinstance(answers, list):
        return []

    records: list[str] = []
    for entry in answers:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") != 16:
            continue
        raw_val = entry.get("data")
        if isinstance(raw_val, str) and raw_val.strip():
            records.append(_normalize_txt_value(raw_val))
    return records


async def resolve_txt_records(record_name: str) -> list[str]:
    """Resolve TXT records via the injectable test hook or default DoH resolver."""
    if dns_txt_resolver is not None:
        result = dns_txt_resolver(record_name)
        if inspect.isawaitable(result):
            result = await result
        return [_normalize_txt_value(str(item)) for item in (result or []) if str(item).strip()]
    return await _default_resolve_txt_records(record_name)


@router.get("/tenant/config")
async def get_tenant_config(request: Request):
    """Return safe public host role and tenant branding config before login."""
    return _build_public_config(request)


@router.get("/tenant/usage")
async def get_tenant_usage(
    deliveries_limit: int = 20,
    session: AuthenticatedSession = Depends(require_session),
):
    """Return authenticated tenant-scoped plan limits, usage counts, flags, and receipts."""
    try:
        provider_settings = get_tenant_provider_settings(session.tenant_id)
        limits = get_tenant_quota_limits(session.tenant_id)
        quota_usage = get_tenant_quota_usage(session.tenant_id)
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    bounded_limit = max(1, min(int(deliveries_limit), 100))
    deliveries = list_outbound_deliveries(session.tenant_id, limit=bounded_limit)
    active_sse = active_sse_connection_count(session.tenant_id)

    return {
        "tenant_id": session.tenant_id,
        "plan_tier": limits.plan_tier,
        "limits": {
            "daily_webhook_limit": limits.daily_webhook_limit,
            "monthly_ticket_limit": limits.monthly_ticket_limit,
            "max_sse_connections": limits.max_sse_connections,
        },
        "usage": {
            "daily_webhooks": quota_usage["daily_webhooks"],
            "monthly_tickets": quota_usage["monthly_tickets"],
            "active_sse_connections": active_sse,
        },
        "feature_flags": {
            "outbound_intercom_enabled": (
                provider_settings.get("outbound_intercom_enabled") is True
            ),
            "outbound_slack_enabled": (
                provider_settings.get("outbound_slack_enabled") is True
            ),
        },
        "outbound_deliveries": deliveries,
    }


@router.get("/admin/config")
async def get_admin_config(request: Request):
    """Return safe public host config for the platform admin console host."""
    return _build_public_config(request, force_role="admin")


@router.get("/tenant/custom-domain")
async def get_custom_domain(
    session: AuthenticatedSession = Depends(require_session),
):
    """Return current custom domain state and DNS TXT/CNAME verification instructions."""
    with get_control_session() as conn:
        row = conn.execute(
            """SELECT custom_domain, custom_domain_verified, settings_json, created_at, status
               FROM tenants
               WHERE id = ?""",
            (session.tenant_id,),
        ).fetchone()

    if row is None or row["status"] == "deleted":
        raise HTTPException(status_code=404, detail="Tenant not found")

    custom_domain = row["custom_domain"]
    raw_settings = _parse_raw_settings_json(row["settings_json"])
    txt_token = (
        _expected_txt_token(
            tenant_id=session.tenant_id,
            custom_domain=custom_domain,
            raw_settings=raw_settings,
            created_at=row["created_at"],
        )
        if custom_domain
        else None
    )
    return _format_custom_domain_response(
        custom_domain=custom_domain,
        verified=bool(row["custom_domain_verified"]),
        txt_token=txt_token,
    )


@router.put("/tenant/custom-domain")
async def put_custom_domain(
    payload: CustomDomainRequest,
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Configure a tenant custom domain and generate a fresh TXT verification token."""
    validated_domain = validate_custom_domain(payload.custom_domain)
    txt_token = f"nexus-verify={secrets.token_hex(16)}"
    now_str = format_utc(utc_now())
    client_ip = get_client_ip(request)

    with get_control_session(immediate=True) as conn:
        row = conn.execute(
            "SELECT settings_json, status FROM tenants WHERE id = ?",
            (session.tenant_id,),
        ).fetchone()
        if row is None or row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")

        conflict = conn.execute(
            "SELECT id FROM tenants WHERE custom_domain = ? AND id != ?",
            (validated_domain, session.tenant_id),
        ).fetchone()
        if conflict is not None:
            raise HTTPException(
                status_code=409,
                detail="Custom domain is already configured by another workspace",
            )

        raw_settings = _parse_raw_settings_json(row["settings_json"])
        raw_settings[_TXT_TOKEN_KEY] = txt_token

        conn.execute(
            """UPDATE tenants
               SET custom_domain = ?,
                   custom_domain_verified = 0,
                   settings_json = ?,
                   updated_at = ?
               WHERE id = ?""",
            (
                validated_domain,
                json.dumps(raw_settings, sort_keys=True),
                now_str,
                session.tenant_id,
            ),
        )
        record_audit_event(
            action="tenant.custom_domain_configured",
            actor_type="user",
            actor_id=session.user_id,
            tenant_id=session.tenant_id,
            target_type="tenant",
            target_id=session.tenant_id,
            detail={"custom_domain": validated_domain},
            ip_address=client_ip,
            conn=conn,
        )

    return _format_custom_domain_response(
        custom_domain=validated_domain,
        verified=False,
        txt_token=txt_token,
        status="pending_verification",
    )


@router.post("/tenant/custom-domain/verify")
async def verify_custom_domain(
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Verify domain ownership by checking DNS TXT records for _nexus-verify.<domain>."""
    with get_control_session() as conn:
        row = conn.execute(
            """SELECT custom_domain, custom_domain_verified, settings_json, created_at, status
               FROM tenants
               WHERE id = ?""",
            (session.tenant_id,),
        ).fetchone()

    if row is None or row["status"] == "deleted":
        raise HTTPException(status_code=404, detail="Tenant not found")

    custom_domain = row["custom_domain"]
    if not custom_domain:
        raise HTTPException(
            status_code=400,
            detail="No custom domain is configured for this workspace",
        )

    raw_settings = _parse_raw_settings_json(row["settings_json"])
    expected_token = _expected_txt_token(
        tenant_id=session.tenant_id,
        custom_domain=custom_domain,
        raw_settings=raw_settings,
        created_at=row["created_at"],
    )
    record_name = _txt_record_name(custom_domain)

    try:
        txt_records = await resolve_txt_records(record_name)
    except Exception as exc:
        logger.warning(
            "custom_domain_dns_lookup_failed tenant_id=%s domain=%s error=%s",
            session.tenant_id,
            custom_domain,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=400,
            detail="DNS TXT lookup failed; unable to verify domain ownership",
        ) from exc

    matched = any(
        hmac.compare_digest(candidate, expected_token)
        for candidate in txt_records
    )
    if not matched:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Expected TXT verification record was not found for {record_name}. "
                "Please wait for DNS propagation and try again."
            ),
        )

    now_str = format_utc(utc_now())
    client_ip = get_client_ip(request)
    with get_control_session(immediate=True) as conn:
        current = conn.execute(
            "SELECT custom_domain, status FROM tenants WHERE id = ?",
            (session.tenant_id,),
        ).fetchone()
        if current is None or current["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")
        if current["custom_domain"] != custom_domain:
            raise HTTPException(
                status_code=409,
                detail="Custom domain changed during verification; please retry",
            )

        conn.execute(
            """UPDATE tenants
               SET custom_domain_verified = 1, updated_at = ?
               WHERE id = ?""",
            (now_str, session.tenant_id),
        )
        record_audit_event(
            action="tenant.custom_domain_verified",
            actor_type="user",
            actor_id=session.user_id,
            tenant_id=session.tenant_id,
            target_type="tenant",
            target_id=session.tenant_id,
            detail={"custom_domain": custom_domain},
            ip_address=client_ip,
            conn=conn,
        )

    response = _format_custom_domain_response(
        custom_domain=custom_domain,
        verified=True,
        txt_token=expected_token,
        status="verified",
    )
    response["verified"] = True
    return response


@router.delete("/tenant/custom-domain")
async def delete_custom_domain(
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Remove the tenant's custom domain and TXT verification token."""
    now_str = format_utc(utc_now())
    client_ip = get_client_ip(request)

    with get_control_session(immediate=True) as conn:
        row = conn.execute(
            "SELECT custom_domain, settings_json, status FROM tenants WHERE id = ?",
            (session.tenant_id,),
        ).fetchone()
        if row is None or row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Tenant not found")

        previous_domain = row["custom_domain"]
        raw_settings = _parse_raw_settings_json(row["settings_json"])
        raw_settings.pop(_TXT_TOKEN_KEY, None)

        conn.execute(
            """UPDATE tenants
               SET custom_domain = NULL,
                   custom_domain_verified = 0,
                   settings_json = ?,
                   updated_at = ?
               WHERE id = ?""",
            (
                json.dumps(raw_settings, sort_keys=True),
                now_str,
                session.tenant_id,
            ),
        )
        record_audit_event(
            action="tenant.custom_domain_removed",
            actor_type="user",
            actor_id=session.user_id,
            tenant_id=session.tenant_id,
            target_type="tenant",
            target_id=session.tenant_id,
            detail={"previous_domain": previous_domain},
            ip_address=client_ip,
            conn=conn,
        )

    return {
        "status": "removed",
        "custom_domain": None,
        "custom_domain_verified": False,
    }
