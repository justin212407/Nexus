"""Structured logging, request IDs, and secret redaction."""

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import datetime, timezone

from config import settings

_request_id: ContextVar[str] = ContextVar("request_id", default="-")

_EMAIL_PATTERN = re.compile(
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])"
)
_COOKIE_PATTERN = re.compile(
    r"(?i)\b(cookie|set-cookie)\s*:\s*[^\n]+"
)
_KEY_VALUE_PATTERN = re.compile(
    r"(?ix)"
    r"[\"']?("
    r"access[_-]?token|refresh[_-]?token|api[_-]?key|authorization|"
    r"proxy-authorization|x-hub-signature(?:-256)?|token|secret|"
    r"password|private[_-]?key|client[_-]?secret"
    r")[\"']?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_PATTERN = re.compile(
    r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{8,})"
)
_TOKEN_PATTERN = re.compile(
    r"\b(sk-[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9-]{8,}|"
    r"ghp_[A-Za-z0-9]{8,}|gho_[A-Za-z0-9]{8,}|"
    r"github_pat_[A-Za-z0-9_]{8,}|lin_api_[A-Za-z0-9]{8,}|"
    r"sha(?:1|256)=[A-Fa-f0-9]{8,})\b"
)


def set_request_id(value: str):
    """Set the request ID for the current context."""
    return _request_id.set(value)


def reset_request_id(token) -> None:
    """Reset the request ID context."""
    _request_id.reset(token)


def get_request_id() -> str:
    """Return the request ID for the current context."""
    return _request_id.get()


def redact_text(value: str) -> str:
    """Remove emails and common secret shapes from a log message."""
    if not value:
        return value

    text = _COOKIE_PATTERN.sub(lambda match: f"{match.group(1)}: [REDACTED]", value)
    text = _EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)
    text = _BEARER_PATTERN.sub(lambda match: f"{match.group(1)} [REDACTED]", text)
    text = _KEY_VALUE_PATTERN.sub(
        lambda match: f"{match.group(1)}=[REDACTED]",
        text,
    )
    text = _TOKEN_PATTERN.sub("[REDACTED]", text)
    return text


class JsonFormatter(logging.Formatter):
    """Render log records as one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
            "request_id": redact_text(get_request_id()),
        }

        for field in ("method", "path", "status", "duration_ms"):
            if hasattr(record, field):
                value = getattr(record, field)
                payload[field] = redact_text(value) if isinstance(value, str) else value

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, default=str)


_configured = False


def configure_logging() -> None:
    """Configure JSON logging once for the process."""
    global _configured
    if _configured:
        return

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO))

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True

    _configured = True
