"""Origin/Referer validation and constant-time CSRF token verification."""

from __future__ import annotations

import hmac
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from config import settings
from security.hosts import normalize_host

STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _effective_port(scheme: str, port: int | None) -> int | None:
    if port is not None:
        return port
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _extract_host_and_port(raw_host: str) -> tuple[str, int | None]:
    host_str = raw_host.strip().lower()
    if not host_str:
        return "", None

    if host_str.startswith("["):
        end = host_str.find("]")
        if end == -1:
            return normalize_host(host_str), None
        host = host_str[: end + 1]
        rest = host_str[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None

    if host_str.count(":") == 1:
        name, _, port_str = host_str.partition(":")
        if port_str.isdigit():
            return normalize_host(name), int(port_str)

    return normalize_host(host_str), None


def _expected_scheme(request: Request) -> str:
    if settings.PRODUCTION_MODE:
        return "https"
    if settings.TRUST_PROXY_HEADERS:
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "")
            .split(",", 1)[0]
            .strip()
            .lower()
        )
        if forwarded_proto in ("http", "https"):
            return forwarded_proto
    return request.url.scheme.lower()


def _origin_matches_request(raw_origin_url: str, request: Request) -> bool:
    if not raw_origin_url or raw_origin_url.strip().lower() == "null":
        return False

    try:
        parsed = urlparse(raw_origin_url.strip())
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return False

    expected_scheme = _expected_scheme(request)
    if expected_scheme in ("http", "https") and scheme != expected_scheme:
        return False

    req_host, req_port = _extract_host_and_port(request.headers.get("host", ""))
    origin_host, origin_port = _extract_host_and_port(parsed.netloc)
    if not req_host or not origin_host:
        return False

    if origin_host != req_host:
        return False

    return _effective_port(scheme, origin_port) == _effective_port(expected_scheme, req_port)


def verify_same_origin(request: Request) -> None:
    """Validate that Origin (or Referer fallback) matches the request host origin."""
    origin = request.headers.get("origin")
    if origin is not None:
        if not _origin_matches_request(origin, request):
            raise HTTPException(
                status_code=403,
                detail="Cross-origin request rejected",
            )
        return

    referer = request.headers.get("referer")
    if referer is not None:
        if not _origin_matches_request(referer, request):
            raise HTTPException(
                status_code=403,
                detail="Cross-origin request rejected",
            )
        return

    raise HTTPException(
        status_code=403,
        detail="Origin or Referer header required",
    )


def validate_csrf_token(request: Request, expected_csrf_token: str) -> None:
    """Verify X-CSRF-Token against the active session token in constant time."""
    provided = request.headers.get("x-csrf-token", "")
    if (
        not provided
        or not expected_csrf_token
        or not hmac.compare_digest(
            provided.encode("utf-8"),
            expected_csrf_token.encode("utf-8"),
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid CSRF token",
        )


def verify_csrf(request: Request, expected_csrf_token: str) -> None:
    """Enforce both same-origin check and CSRF token match for mutating requests."""
    if request.method.upper() not in STATE_CHANGING_METHODS:
        return
    verify_same_origin(request)
    validate_csrf_token(request, expected_csrf_token)
