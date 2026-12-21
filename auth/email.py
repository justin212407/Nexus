"""Transactional email delivery over HTTPS (Brevo, Resend, and non-prod outbox)."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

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


def build_tenant_base_url(tenant_slug: str, request: Request | None = None) -> str:
    """Build the public base URL for a tenant's workspace."""
    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    scheme = (settings.APP_PUBLIC_SCHEME or "https").strip().lower()
    if scheme not in ("http", "https"):
        scheme = "https"

    if base_domain:
        return f"{scheme}://{tenant_slug}.{base_domain}"

    if request is not None:
        host = request.headers.get("host", "localhost").strip()
        req_scheme = request.url.scheme.lower() if request.url.scheme else "http"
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
