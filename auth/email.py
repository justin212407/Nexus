"""Transactional email delivery over HTTPS (Brevo, Resend, and non-prod outbox)."""

from __future__ import annotations

import html
import ipaddress
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import Request

from config import settings

logger = logging.getLogger("nexus.auth.email")

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
RESEND_API_URL = "https://api.resend.com/emails"
_HTTP_TIMEOUT_SECONDS = 10.0

# Optional test transport override for mocked HTTPS delivery tests.
_http_transport: httpx.AsyncBaseTransport | None = None


class EmailDeliveryError(RuntimeError):
    """Raised when transactional email cannot be sent."""


@dataclass(frozen=True)
class EmailMessage:
    """In-memory representation of a dispatched transactional email."""

    to: str
    subject: str
    text_body: str
    html_body: str
    template: str
    tenant_slug: str


_outbox: list[EmailMessage] = []


def get_outbox() -> list[EmailMessage]:
    """Return emails captured by the non-production in-memory backend."""
    return list(_outbox)


def clear_outbox() -> None:
    """Clear the non-production in-memory outbox."""
    _outbox.clear()


_LOCAL_HTTP_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "testserver"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_HOSTNAME_RE = re.compile(
    r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\Z"
)


def _is_valid_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253:
        return False
    if _HOSTNAME_RE.fullmatch(hostname):
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _format_netloc(hostname: str, port: int | None) -> str:
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        return f"{host_part}:{port}"
    return host_part


def validate_public_base_url(raw_url: str) -> str:
    """Validate and normalize a configured public base URL.

    Requires ``https://`` (or ``http://`` only outside ``PRODUCTION_MODE`` for
    localhost/127.0.0.1/testserver), strips trailing slashes, and rejects
    embedded credentials, query strings, fragments, whitespace, and control
    characters.
    """
    if not isinstance(raw_url, str):
        raise ValueError("APP_PUBLIC_URL must be a string")
    if _CONTROL_CHAR_RE.search(raw_url):
        raise ValueError("APP_PUBLIC_URL must not contain control characters or newlines")

    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("APP_PUBLIC_URL must not be empty")
    if _WHITESPACE_RE.search(cleaned):
        raise ValueError("APP_PUBLIC_URL must not contain whitespace")
    if any(ch in cleaned for ch in ("?", "#", ";", "\\")):
        raise ValueError("APP_PUBLIC_URL must not include query strings, fragments, or backslashes")

    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ValueError("APP_PUBLIC_URL is not a valid URL") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ValueError("APP_PUBLIC_URL must use https://")

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError("APP_PUBLIC_URL must not contain embedded credentials")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError("APP_PUBLIC_URL must not include query strings or fragments")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_valid_hostname(hostname):
        raise ValueError("APP_PUBLIC_URL must include a valid hostname")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("APP_PUBLIC_URL contains an invalid port") from exc
    if port is not None and port <= 0:
        raise ValueError("APP_PUBLIC_URL contains an invalid port")

    if scheme == "http" and (settings.PRODUCTION_MODE or hostname not in _LOCAL_HTTP_HOSTS):
        raise ValueError(
            "APP_PUBLIC_URL must use https:// (http:// is allowed only for localhost outside production)"
        )

    normalized_path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{_format_netloc(hostname, port)}{normalized_path}"


def extract_forwarded_host(request: Request) -> str | None:
    """Return the first validated ``X-Forwarded-Host`` value, or ``None`` if absent/invalid."""
    raw_header = request.headers.get("x-forwarded-host")
    if not raw_header or not isinstance(raw_header, str):
        return None
    if _CONTROL_CHAR_RE.search(raw_header):
        return None

    candidate = raw_header.split(",", 1)[0].strip()
    if not candidate or _WHITESPACE_RE.search(candidate):
        return None
    if any(ch in candidate for ch in ("/", "\\", "@", "?", "#", ";")):
        return None

    try:
        parsed = urlparse(f"http://{candidate}")
    except ValueError:
        return None

    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_valid_hostname(hostname):
        return None

    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port <= 0:
        return None

    return _format_netloc(hostname, port)


def extract_forwarded_proto(request: Request) -> str | None:
    """Return the first validated ``X-Forwarded-Proto`` value (``http`` or ``https``)."""
    raw_header = request.headers.get("x-forwarded-proto")
    if not raw_header or not isinstance(raw_header, str):
        return None
    if _CONTROL_CHAR_RE.search(raw_header):
        return None

    candidate = raw_header.split(",", 1)[0].strip().lower()
    if candidate in ("http", "https"):
        return candidate
    return None


def build_tenant_base_url(tenant_slug: str, request: Request | None = None) -> str:
    """Build the public base URL for a tenant's workspace."""
    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    scheme = (settings.APP_PUBLIC_SCHEME or "https").strip().lower()
    if scheme not in ("http", "https"):
        scheme = "https"

    if base_domain:
        return f"{scheme}://{tenant_slug}.{base_domain}"

    if settings.APP_PUBLIC_URL and settings.APP_PUBLIC_URL.strip():
        return validate_public_base_url(settings.APP_PUBLIC_URL)

    if request is not None:
        if settings.PRODUCTION_MODE:
            req_scheme = "https"
        elif settings.TRUST_PROXY_HEADERS:
            req_scheme = extract_forwarded_proto(request) or (
                request.url.scheme.lower() if request.url.scheme else "http"
            )
        else:
            req_scheme = request.url.scheme.lower() if request.url.scheme else "http"

        forwarded_host = (
            extract_forwarded_host(request) if settings.TRUST_PROXY_HEADERS else None
        )
        host = forwarded_host or request.headers.get("host", "localhost").strip()
        return f"{req_scheme}://{host}"

    return f"{scheme}://localhost"


async def send_email(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    template: str,
    tenant_slug: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Send a transactional email via the configured HTTPS provider.

    Verification tokens, reset tokens, email bodies, and raw API keys are
    never written to logs.
    """
    provider = (settings.EMAIL_PROVIDER or "none").strip().lower()
    from_email = (settings.EMAIL_FROM or "").strip()

    if provider == "none":
        if settings.PRODUCTION_MODE:
            raise EmailDeliveryError(
                "EMAIL_PROVIDER must be configured when PRODUCTION_MODE is enabled"
            )
        _outbox.append(
            EmailMessage(
                to=to_email,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                template=template,
                tenant_slug=tenant_slug,
            )
        )
        logger.info("email_queued provider=none template=%s", template)
        return

    if not from_email:
        raise EmailDeliveryError("EMAIL_FROM must be configured")

    if provider == "brevo":
        api_key = settings.BREVO_API_KEY.strip()
        if not api_key:
            raise EmailDeliveryError("BREVO_API_KEY must be configured")
        url = BREVO_API_URL
        headers = {
            "api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload: dict[str, Any] = {
            "sender": {"email": from_email, "name": "NEXUS"},
            "to": [{"email": to_email}],
            "subject": subject,
            "textContent": text_body,
            "htmlContent": html_body,
        }
    elif provider == "resend":
        api_key = settings.RESEND_API_KEY.strip()
        if not api_key:
            raise EmailDeliveryError("RESEND_API_KEY must be configured")
        url = RESEND_API_URL
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }
    else:
        raise EmailDeliveryError(f"Unsupported EMAIL_PROVIDER: {provider!r}")

    effective_transport = transport if transport is not None else _http_transport
    client_kwargs: dict[str, Any] = {"timeout": _HTTP_TIMEOUT_SECONDS}
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        logger.error(
            "email_delivery_failed provider=%s template=%s error=%s",
            provider,
            template,
            type(exc).__name__,
        )
        raise EmailDeliveryError("Failed to contact transactional email provider") from exc

    if response.status_code < 200 or response.status_code >= 300:
        logger.error(
            "email_delivery_rejected provider=%s template=%s status=%s",
            provider,
            template,
            response.status_code,
        )
        raise EmailDeliveryError(
            f"Email provider rejected request with status {response.status_code}"
        )

    logger.info("email_sent provider=%s template=%s", provider, template)


async def send_verification_email(
    *,
    to_email: str,
    tenant_slug: str,
    display_name: str,
    raw_token: str,
    base_url: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Send a single-use account verification email."""
    verify_url = f"{base_url.rstrip('/')}/verify-email?{urlencode({'token': raw_token})}"
    subject = f"Verify your NEXUS workspace ({display_name})"
    text_body = (
        f"Welcome to NEXUS.\n\n"
        f"Verify your email address to activate the {display_name} workspace:\n"
        f"{verify_url}\n\n"
        f"This link expires in 24 hours and can only be used once.\n"
    )
    safe_name = html.escape(display_name)
    safe_url = html.escape(verify_url, quote=True)
    html_body = (
        f"<p>Welcome to NEXUS.</p>"
        f"<p>Verify your email address to activate <strong>{safe_name}</strong>:</p>"
        f"<p><a href=\"{safe_url}\">Verify email address</a></p>"
        f"<p>This link expires in 24 hours and can only be used once.</p>"
    )
    await send_email(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        template="email_verify",
        tenant_slug=tenant_slug,
        transport=transport,
    )


async def send_password_reset_email(
    *,
    to_email: str,
    tenant_slug: str,
    raw_token: str,
    base_url: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Send a single-use password reset email."""
    reset_url = f"{base_url.rstrip('/')}/reset-password?{urlencode({'token': raw_token})}"
    subject = "Reset your NEXUS password"
    text_body = (
        f"A password reset was requested for your NEXUS account.\n\n"
        f"Reset your password using this one-time link:\n"
        f"{reset_url}\n\n"
        f"This link expires in 1 hour. If you did not request this, you can ignore this email.\n"
    )
    safe_url = html.escape(reset_url, quote=True)
    html_body = (
        f"<p>A password reset was requested for your NEXUS account.</p>"
        f"<p><a href=\"{safe_url}\">Reset password</a></p>"
        f"<p>This link expires in 1 hour. If you did not request this, you can ignore this email.</p>"
    )
    await send_email(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        template="password_reset",
        tenant_slug=tenant_slug,
        transport=transport,
    )
