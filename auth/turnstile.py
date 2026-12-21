"""Cloudflare Turnstile verification over HTTPS with fail-closed behavior."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings

logger = logging.getLogger("nexus.auth.turnstile")

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
_HTTP_TIMEOUT_SECONDS = 5.0

# Optional test transport override for mocked HTTPS verification tests.
_http_transport: httpx.AsyncBaseTransport | None = None


class TurnstileVerificationError(Exception):
    """Raised when Cloudflare Turnstile verification fails or is misconfigured."""

    def __init__(self, detail: str, *, status_code: int = 403):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def is_turnstile_required() -> bool:
    """Return True whenever Turnstile must be enforced on signup.

    Fails closed in PRODUCTION_MODE, when TURNSTILE_ENABLED is true, or
    whenever TURNSTILE_SECRET_KEY is configured outside DEMO_MODE. In local
    non-production DEMO_MODE without TURNSTILE_ENABLED, skips external calls
    to Cloudflare to honor the DEMO_MODE contract.
    """
    if settings.PRODUCTION_MODE:
        return True
    if settings.TURNSTILE_ENABLED:
        return True
    if settings.DEMO_MODE:
        return False
    if settings.TURNSTILE_SECRET_KEY.strip():
        return True
    return False


async def verify_turnstile(
    token: str | None,
    *,
    remote_ip: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Verify a Cloudflare Turnstile response token over HTTPS."""
    if not is_turnstile_required():
        return

    secret_key = settings.TURNSTILE_SECRET_KEY.strip()
    if not secret_key:
        logger.error("turnstile_misconfigured reason=missing_secret_key")
        raise TurnstileVerificationError(
            "Turnstile verification is unavailable",
            status_code=503,
        )

    cleaned_token = (token or "").strip()
    if not cleaned_token:
        raise TurnstileVerificationError(
            "Turnstile verification required",
            status_code=403,
        )

    form_data: dict[str, str] = {
        "secret": secret_key,
        "response": cleaned_token,
    }
    if remote_ip and remote_ip != "unknown":
        form_data["remoteip"] = remote_ip

    effective_transport = transport if transport is not None else _http_transport
    client_kwargs: dict[str, Any] = {"timeout": _HTTP_TIMEOUT_SECONDS}
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(TURNSTILE_VERIFY_URL, data=form_data)
    except httpx.HTTPError as exc:
        logger.warning("turnstile_request_failed error=%s", type(exc).__name__)
        raise TurnstileVerificationError(
            "Turnstile verification failed",
            status_code=403,
        ) from exc

    if response.status_code != 200:
        logger.warning("turnstile_http_rejected status=%s", response.status_code)
        raise TurnstileVerificationError(
            "Turnstile verification failed",
            status_code=403,
        )

    try:
        payload = response.json()
    except ValueError as exc:
        logger.warning("turnstile_invalid_json")
        raise TurnstileVerificationError(
            "Turnstile verification failed",
            status_code=403,
        ) from exc

    if not isinstance(payload, dict) or payload.get("success") is not True:
        logger.info("turnstile_challenge_rejected")
        raise TurnstileVerificationError(
            "Turnstile verification failed",
            status_code=403,
        )
