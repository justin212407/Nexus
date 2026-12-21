"""Pure ASGI middleware for production security concerns."""

import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from config import settings
from security.hosts import allowed_host_patterns, is_host_allowed, normalize_host
from security.logging import reset_request_id, set_request_id
from security.rate_limit import SlidingWindowLimiter

logger = logging.getLogger("nexus.request")

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}

_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_RATE_LIMIT_SKIP_PATHS = {
    "/health",
    "/ready",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
}


class RequestContextMiddleware:
    """Attach a request ID, emit a completion log, and return the ID header."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = (
            incoming
            if incoming and _REQUEST_ID_PATTERN.match(incoming)
            else uuid.uuid4().hex
        )
        scope.setdefault("state", {})["request_id"] = request_id
        token = set_request_id(request_id)
        status_code = {"value": 500}
        started = time.perf_counter()

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                status_code["value"] = message["status"]
                MutableHeaders(scope=message).setdefault("X-Request-ID", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            logger.info(
                "request_completed",
                extra={
                    "method": scope.get("method", ""),
                    "path": scope.get("path", ""),
                    "status": status_code["value"],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            reset_request_id(token)


class HostAllowlistMiddleware:
    """Reject requests for unknown hosts before they reach the app."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        host = normalize_host(Headers(scope=scope).get("host"))
        if not host or not is_host_allowed(host, allowed_host_patterns()):
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class _BodyTooLarge(Exception):
    """Raised when a request body exceeds the configured limit."""


class MaxBodySizeMiddleware:
    """Reject requests whose declared or streamed body is too large."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_length = Headers(scope=scope).get("content-length")
        if raw_length:
            try:
                content_length = int(raw_length)
            except ValueError:
                content_length = 0
            if content_length > settings.MAX_REQUEST_BYTES:
                response = JSONResponse(
                    {"detail": "Request body too large"},
                    status_code=413,
                )
                await response(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > settings.MAX_REQUEST_BYTES:
                    raise _BodyTooLarge
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            if response_started:
                return
            response = JSONResponse(
                {"detail": "Request body too large"},
                status_code=413,
            )
            await response(scope, receive, send)


class RateLimitMiddleware:
    """Apply separate in-memory limits to webhook and dashboard traffic."""

    def __init__(
        self,
        app,
        general_limiter: SlidingWindowLimiter,
        webhook_limiter: SlidingWindowLimiter,
    ):
        self.app = app
        self.general_limiter = general_limiter
        self.webhook_limiter = webhook_limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if not (settings.RATE_LIMIT_ENABLED or settings.PRODUCTION_MODE):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if scope.get("method") == "OPTIONS" or self._skip_path(path):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        client = scope.get("client") or ("unknown", 0)
        client_ip = client[0]
        if settings.TRUST_PROXY_HEADERS:
            forwarded = headers.get("x-forwarded-for", "")
            if forwarded:
                client_ip = forwarded.split(",", 1)[0].strip() or client_ip

        bucket = "webhook" if path.startswith("/webhook") else "api"
        limiter = self.webhook_limiter if bucket == "webhook" else self.general_limiter

        allowed, retry_after = limiter.allow(f"{client_ip}:{bucket}")
        if not allowed:
            response = JSONResponse(
                {"detail": "Too many requests"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    @staticmethod
    def _skip_path(path: str) -> bool:
        return path in _RATE_LIMIT_SKIP_PATHS or path.startswith(
            ("/assets/", "/static/", "/docs/", "/redoc/")
        )


class SecurityHeadersMiddleware:
    """Add browser and transport security headers to every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)

                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)

                if settings.SECURE_HEADERS and not path.startswith(
                    ("/docs", "/redoc")
                ):
                    headers.setdefault(
                        "Content-Security-Policy",
                        _CONTENT_SECURITY_POLICY,
                    )

                if settings.PRODUCTION_MODE:
                    headers.setdefault(
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )

            await send(message)

        await self.app(scope, receive, send_with_headers)
