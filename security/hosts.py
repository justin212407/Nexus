"""Host allowlisting for production requests."""

from fnmatch import fnmatchcase

from config import settings


def normalize_host(raw_host: str | None) -> str:
    """Return a lowercase hostname without a port."""
    if not raw_host:
        return ""

    host = raw_host.strip().lower().rstrip(".")

    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host

    if host.count(":") == 1:
        name, separator, port = host.partition(":")
        if separator and port.isdigit():
            return name

    return host


def allowed_host_patterns() -> list[str]:
    """Build the allowed host patterns from settings and the base domain."""
    patterns = [
        value.strip().lower()
        for value in settings.ALLOWED_HOSTS.split(",")
        if value.strip()
    ]

    base_domain = settings.BASE_DOMAIN.strip().lower().rstrip(".")
    if base_domain:
        patterns.extend(
            [
                base_domain,
                f"www.{base_domain}",
                f"admin.{base_domain}",
                f"*.{base_domain}",
            ]
        )

    return list(dict.fromkeys(patterns))


def is_host_allowed(host: str, patterns: list[str] | None = None) -> bool:
    """Return True when a normalized host matches an allowed pattern."""
    if not host:
        return False

    patterns = allowed_host_patterns() if patterns is None else patterns
    if not patterns:
        return False

    for pattern in patterns:
        if pattern == "*":
            return True
        if pattern.startswith("*."):
            suffix = pattern[1:]
            if host.endswith(suffix):
                return True
        elif host == pattern or fnmatchcase(host, pattern):
            return True

    return False
