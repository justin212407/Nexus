"""Per-tenant configuration loader and direct HTTP signal provider adapters.

Implements ADR 0006 (fresh per-tenant secret decryption without global env fallbacks)
and ADR 0007 (direct Intercom, Sentry, and GitHub HTTP adapters returning rows that
strictly conform to the canonical Nexus signal schema, with optional Coral routing).
"""

from __future__ import annotations

import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from models.ticket import TicketContext
from pipeline.state import TenantConfig
from tenants.secrets import (
    SUPPORTED_LLM_PROVIDERS,
    InvalidTenantSettingsError,
    get_tenant_provider_settings,
    get_tenant_secret,
    redact_secret_value,
    validate_github_repo,
    validate_llm_base_url,
    validate_sentry_org,
)

logger = logging.getLogger(__name__)

# Canonical signal row column contract matching coral/queries.py, mock_data/coral_result_*.json,
# agents/signal_agent.py, and tests/coral_contract.py.
SIGNAL_COLUMNS: tuple[str, ...] = (
    "sentry_issue_id",
    "error_title",
    "error_culprit",
    "error_level",
    "error_occurrences",
    "error_first_seen",
    "error_last_seen",
    "affected_users",
    "slack_thread_ts",
    "slack_message",
    "slack_author",
    "slack_channel",
    "deploy_sha",
    "deploy_time",
    "deploy_description",
    "linear_issue_id",
    "linear_title",
    "linear_status",
    "linear_assignee",
)

SUPPORTED_SIGNAL_ADAPTERS: frozenset[str] = frozenset({"direct", "coral"})

DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BASE_DELAY_SECONDS = 0.25
MAX_RESPONSE_BYTES = 262_144  # 256 KiB

INTERCOM_CONVERSATION_URL_TEMPLATE = "https://api.intercom.io/conversations/{ticket_id}"
SENTRY_ISSUES_URL_TEMPLATE = (
    "https://sentry.io/api/0/organizations/{sentry_org}/issues/?query=is:unresolved&limit=5"
)
GITHUB_DEPLOYMENTS_URL_TEMPLATE = (
    "https://api.github.com/repos/{github_repo}/deployments?per_page=5"
)

PRODUCTION_DEPLOYMENT_ENVIRONMENTS: frozenset[str] = frozenset({"production", "prod"})

# Optional test transport override for deterministic pipeline tests.
_http_transport: httpx.BaseTransport | None = None
_sleep = time.sleep


class TenantProviderError(RuntimeError):
    """Scoped error raised when a tenant's provider integration or config fails.

    Always identifies a single tenant_id and provider with secrets redacted.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        provider: str,
        detail: str,
        status_code: int | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.provider = provider
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"[{tenant_id}] {provider} provider error: {detail}")


class TenantConfigurationError(TenantProviderError):
    """Raised when a tenant lacks required non-secret settings or encrypted secrets."""


def empty_signal_row() -> dict[str, Any]:
    """Return a single canonical signal row with all fields initialized to empty defaults."""
    row: dict[str, Any] = {column: None for column in SIGNAL_COLUMNS}
    row["error_occurrences"] = 0
    row["affected_users"] = 0
    return row


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return _to_utc(parsed)


def _extract_sentry_user_emails(item: dict[str, Any]) -> set[str]:
    emails: set[str] = set()
    for key in ("userEmail", "user_email", "email"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            emails.add(val.strip().lower())

    user_obj = item.get("user")
    if isinstance(user_obj, dict):
        val = user_obj.get("email")
        if isinstance(val, str) and val.strip():
            emails.add(val.strip().lower())

    metadata = item.get("metadata")
    if isinstance(metadata, dict):
        for key in ("user_email", "userEmail", "email"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                emails.add(val.strip().lower())

    tags = item.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if not isinstance(tag, dict):
                continue
            tag_key = str(tag.get("key") or "").strip().lower()
            if tag_key in ("user.email", "user_email", "email"):
                val = tag.get("value")
                if isinstance(val, str) and val.strip():
                    emails.add(val.strip().lower())

    return emails


def load_tenant_config(
    tenant_id: str,
    *,
    signal_adapter: str = "direct",
    coral_workspace: str | None = None,
) -> TenantConfig:
    """Load non-secret settings and freshly decrypt per-tenant secrets from the control DB.

    Never reads global environment settings for LLM or provider tokens. Secret rotations
    take effect on the next call without restarting the process.
    """
    normalized_adapter = (signal_adapter or "direct").strip().lower()
    if normalized_adapter not in SUPPORTED_SIGNAL_ADAPTERS:
        raise TenantConfigurationError(
            tenant_id=tenant_id,
            provider="signal_adapter",
            detail=f"Unsupported signal_adapter: {signal_adapter!r}",
        )

    provider_settings = get_tenant_provider_settings(tenant_id)

    llm_provider = (provider_settings.get("llm_provider") or "").strip().lower()
    if llm_provider not in SUPPORTED_LLM_PROVIDERS:
        raise TenantConfigurationError(
            tenant_id=tenant_id,
            provider="llm",
            detail="Tenant llm_provider must be configured as one of: anthropic, openrouter, openai_compatible",
        )

    llm_model = (provider_settings.get("llm_model") or "").strip()
    if not llm_model:
        raise TenantConfigurationError(
            tenant_id=tenant_id,
            provider="llm",
            detail="Tenant llm_model is not configured",
        )

    llm_api_key = get_tenant_secret(tenant_id, "llm")
    if not llm_api_key or not llm_api_key.strip():
        raise TenantConfigurationError(
            tenant_id=tenant_id,
            provider="llm",
            detail="Tenant LLM API key secret is not configured",
        )

    raw_base_url = provider_settings.get("llm_base_url")
    llm_base_url: str | None = None
    if llm_provider == "openai_compatible":
        if not raw_base_url or not str(raw_base_url).strip():
            raise TenantConfigurationError(
                tenant_id=tenant_id,
                provider="llm",
                detail="Tenant llm_base_url is required for openai_compatible providers",
            )
        try:
            llm_base_url = validate_llm_base_url(str(raw_base_url))
        except InvalidTenantSettingsError as exc:
            raise TenantConfigurationError(
                tenant_id=tenant_id,
                provider="llm",
                detail=redact_secret_value(str(exc), llm_api_key),
            ) from exc
    elif raw_base_url and str(raw_base_url).strip():
        try:
            llm_base_url = validate_llm_base_url(str(raw_base_url))
        except InvalidTenantSettingsError as exc:
            raise TenantConfigurationError(
                tenant_id=tenant_id,
                provider="llm",
                detail=redact_secret_value(str(exc), llm_api_key),
            ) from exc

    sentry_org = provider_settings.get("sentry_org")
    if sentry_org:
        try:
            sentry_org = validate_sentry_org(str(sentry_org))
        except InvalidTenantSettingsError as exc:
            raise TenantConfigurationError(
                tenant_id=tenant_id,
                provider="sentry",
                detail=str(exc),
            ) from exc

    github_repo = provider_settings.get("github_repo")
    if github_repo:
        try:
            github_repo = validate_github_repo(str(github_repo))
        except InvalidTenantSettingsError as exc:
            raise TenantConfigurationError(
                tenant_id=tenant_id,
                provider="github",
                detail=str(exc),
            ) from exc

    intercom_token = get_tenant_secret(tenant_id, "intercom")
    sentry_token = get_tenant_secret(tenant_id, "sentry")
    github_token = get_tenant_secret(tenant_id, "github")

    return TenantConfig(
        tenant_id=tenant_id,
        llm_provider=llm_provider,
        llm_model=llm_model,
        llm_api_key=llm_api_key.strip(),
        llm_base_url=llm_base_url,
        intercom_token=intercom_token.strip() if intercom_token else None,
        sentry_token=sentry_token.strip() if sentry_token else None,
        sentry_org=sentry_org,
        github_token=github_token.strip() if github_token else None,
        github_repo=github_repo,
        signal_adapter=normalized_adapter,
        coral_workspace=coral_workspace,
    )


def _retry_delay(attempt: int, base_delay: float) -> float:
    if base_delay <= 0:
        return 0.0
    return base_delay * (2**attempt) + random.uniform(0.0, base_delay)


def _request_json(
    tenant_config: TenantConfig,
    *,
    provider: str,
    url: str,
    headers: dict[str, str],
    transport: httpx.BaseTransport | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY_SECONDS,
) -> Any:
    """Execute a bounded, non-redirecting GET request with jittered retries on transient errors."""
    effective_transport = transport if transport is not None else _http_transport
    secrets = tenant_config.secret_values()
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": False,
    }
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    total_attempts = max(1, max_retries + 1)

    with httpx.Client(**client_kwargs) as client:
        for attempt in range(total_attempts):
            try:
                with client.stream("GET", url, headers=headers) as response:
                    status_code = response.status_code

                    # Transient upstream 5xx -> retry with jitter up to max_retries.
                    if 500 <= status_code < 600:
                        detail = f"Upstream returned HTTP {status_code}"
                        if attempt < total_attempts - 1:
                            delay = _retry_delay(attempt, retry_base_delay)
                            logger.warning(
                                "provider_transient_error tenant_id=%s provider=%s status=%s attempt=%s/%s",
                                tenant_config.tenant_id,
                                provider,
                                status_code,
                                attempt + 1,
                                total_attempts,
                            )
                            if delay > 0:
                                _sleep(delay)
                            continue
                        raise TenantProviderError(
                            tenant_id=tenant_config.tenant_id,
                            provider=provider,
                            status_code=status_code,
                            detail=redact_secret_value(detail, *secrets),
                        )

                    # Do not follow redirects or retry 3xx / 4xx client/auth errors.
                    if 300 <= status_code < 400:
                        raise TenantProviderError(
                            tenant_id=tenant_config.tenant_id,
                            provider=provider,
                            status_code=status_code,
                            detail=f"Unexpected redirect response (HTTP {status_code})",
                        )

                    if status_code in (401, 403):
                        raise TenantProviderError(
                            tenant_id=tenant_config.tenant_id,
                            provider=provider,
                            status_code=status_code,
                            detail=f"Authentication rejected by provider (HTTP {status_code})",
                        )

                    if status_code < 200 or status_code >= 300:
                        raise TenantProviderError(
                            tenant_id=tenant_config.tenant_id,
                            provider=provider,
                            status_code=status_code,
                            detail=f"Provider request failed (HTTP {status_code})",
                        )

                    raw_content_length = response.headers.get("content-length")
                    if raw_content_length is not None:
                        try:
                            if int(raw_content_length) > max_response_bytes:
                                raise TenantProviderError(
                                    tenant_id=tenant_config.tenant_id,
                                    provider=provider,
                                    status_code=status_code,
                                    detail=(
                                        f"Response exceeded maximum size limit "
                                        f"({max_response_bytes} bytes)"
                                    ),
                                )
                        except ValueError:
                            pass

                    chunks: list[bytes] = []
                    total_bytes = 0
                    for chunk in response.iter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > max_response_bytes:
                            raise TenantProviderError(
                                tenant_id=tenant_config.tenant_id,
                                provider=provider,
                                status_code=status_code,
                                detail=(
                                    f"Response exceeded maximum size limit "
                                    f"({max_response_bytes} bytes)"
                                ),
                            )
                        chunks.append(chunk)

                    raw_body = b"".join(chunks)
                    if not raw_body:
                        return None
                    try:
                        return json.loads(raw_body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise TenantProviderError(
                            tenant_id=tenant_config.tenant_id,
                            provider=provider,
                            status_code=status_code,
                            detail=redact_secret_value(
                                f"Invalid JSON response ({type(exc).__name__})",
                                *secrets,
                            ),
                        ) from exc

            except TenantProviderError:
                raise
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ) as exc:
                safe_error = redact_secret_value(
                    f"{type(exc).__name__}: {str(exc)}",
                    *secrets,
                )
                if attempt < total_attempts - 1:
                    delay = _retry_delay(attempt, retry_base_delay)
                    logger.warning(
                        "provider_network_retry tenant_id=%s provider=%s attempt=%s/%s error=%s",
                        tenant_config.tenant_id,
                        provider,
                        attempt + 1,
                        total_attempts,
                        type(exc).__name__,
                    )
                    if delay > 0:
                        _sleep(delay)
                    continue
                raise TenantProviderError(
                    tenant_id=tenant_config.tenant_id,
                    provider=provider,
                    detail=f"Request failed after {total_attempts} attempts ({safe_error})",
                ) from exc
            except httpx.HTTPError as exc:
                safe_error = redact_secret_value(
                    f"{type(exc).__name__}: {str(exc)}",
                    *secrets,
                )
                raise TenantProviderError(
                    tenant_id=tenant_config.tenant_id,
                    provider=provider,
                    detail=f"HTTP client error ({safe_error})",
                ) from exc

    raise TenantProviderError(
        tenant_id=tenant_config.tenant_id,
        provider=provider,
        detail="Request exhausted retries without response",
    )


def _fetch_intercom_conversation(
    tenant_config: TenantConfig,
    ticket: TicketContext,
    **http_kwargs: Any,
) -> dict[str, Any] | None:
    if not tenant_config.intercom_token:
        return None

    encoded_ticket_id = quote(str(ticket.ticket_id), safe="")
    url = INTERCOM_CONVERSATION_URL_TEMPLATE.format(ticket_id=encoded_ticket_id)
    headers = {
        "Authorization": f"Bearer {tenant_config.intercom_token}",
        "Accept": "application/json",
    }
    payload = _request_json(
        tenant_config,
        provider="intercom",
        url=url,
        headers=headers,
        **http_kwargs,
    )
    return payload if isinstance(payload, dict) else None


def _fetch_sentry_issues(
    tenant_config: TenantConfig,
    ticket: TicketContext,
    **http_kwargs: Any,
) -> list[dict[str, Any]]:
    if not tenant_config.sentry_token or not tenant_config.sentry_org:
        return []

    try:
        validated_org = validate_sentry_org(tenant_config.sentry_org)
    except InvalidTenantSettingsError as exc:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="sentry",
            detail=str(exc),
        ) from exc

    url = SENTRY_ISSUES_URL_TEMPLATE.format(sentry_org=validated_org)
    headers = {
        "Authorization": f"Bearer {tenant_config.sentry_token}",
        "Accept": "application/json",
    }
    payload = _request_json(
        tenant_config,
        provider="sentry",
        url=url,
        headers=headers,
        **http_kwargs,
    )
    if not isinstance(payload, list):
        return []

    ticket_utc = _to_utc(ticket.created_at)
    window_start = ticket_utc - timedelta(hours=2)
    window_end = ticket_utc + timedelta(minutes=15)
    customer_email = (ticket.customer_email or "").strip().lower()

    issues: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        issue_id = item.get("shortId") or item.get("id")
        if not issue_id:
            continue

        last_seen_utc = _parse_iso_utc(item.get("lastSeen"))
        if last_seen_utc is None or not (window_start <= last_seen_utc <= window_end):
            continue

        issue_emails = _extract_sentry_user_emails(item)
        if issue_emails and customer_email and customer_email not in issue_emails:
            continue

        issues.append(
            {
                "sentry_issue_id": str(issue_id),
                "error_title": item.get("title"),
                "error_culprit": item.get("culprit"),
                "error_level": item.get("level"),
                "error_occurrences": _safe_int(item.get("count"), default=0),
                "error_first_seen": item.get("firstSeen"),
                "error_last_seen": item.get("lastSeen"),
                "affected_users": _safe_int(item.get("userCount"), default=0),
            }
        )
    return issues


def _fetch_github_deployments(
    tenant_config: TenantConfig,
    ticket: TicketContext,
    **http_kwargs: Any,
) -> list[dict[str, Any]]:
    if not tenant_config.github_token or not tenant_config.github_repo:
        return []

    try:
        validated_repo = validate_github_repo(tenant_config.github_repo)
    except InvalidTenantSettingsError as exc:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="github",
            detail=str(exc),
        ) from exc

    headers = {
        "Authorization": f"Bearer {tenant_config.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    deployments_url = GITHUB_DEPLOYMENTS_URL_TEMPLATE.format(github_repo=validated_repo)
    payload = _request_json(
        tenant_config,
        provider="github",
        url=deployments_url,
        headers=headers,
        **http_kwargs,
    )
    if not isinstance(payload, list) or not payload:
        return []

    ticket_utc = _to_utc(ticket.created_at)
    window_start = ticket_utc - timedelta(hours=6)
    window_end = ticket_utc

    deploys: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        sha = item.get("sha")
        if not sha:
            continue

        env = str(item.get("environment") or "").strip().lower()
        if env not in PRODUCTION_DEPLOYMENT_ENVIRONMENTS:
            continue

        created_at = item.get("created_at")
        created_utc = _parse_iso_utc(created_at)
        if created_utc is None or not (window_start <= created_utc <= window_end):
            continue

        description = item.get("description") or item.get("environment")
        deploys.append(
            {
                "deploy_sha": str(sha),
                "deploy_time": created_at,
                "deploy_description": str(description) if description is not None else None,
            }
        )
    return deploys


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    row = empty_signal_row()
    for column in SIGNAL_COLUMNS:
        if column in raw:
            row[column] = raw[column]
    return row


def fetch_signal_rows(
    tenant_config: TenantConfig,
    ticket: TicketContext,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY_SECONDS,
) -> list[dict[str, Any]]:
    """Fetch tenant-scoped engineering signals conforming strictly to SIGNAL_COLUMNS.

    In direct mode (default), queries Intercom, Sentry, and GitHub directly using the
    tenant's decrypted credentials and leaves Slack/Linear columns as None.
    When signal_adapter == 'coral', delegates to coral.client.coral_query.
    """
    adapter = (tenant_config.signal_adapter or "direct").strip().lower()
    if adapter not in SUPPORTED_SIGNAL_ADAPTERS:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="signal_adapter",
            detail=f"Unsupported signal_adapter: {tenant_config.signal_adapter!r}",
        )

    if adapter == "coral":
        from coral.client import coral_query
        from coral.queries import MASTER_QUERY

        rows = coral_query(sql=MASTER_QUERY, params={"ticket_id": ticket.ticket_id})
        return [_normalize_row(row) for row in rows] if rows else []

    http_kwargs = {
        "transport": transport,
        "timeout": timeout,
        "max_retries": max_retries,
        "max_response_bytes": max_response_bytes,
        "retry_base_delay": retry_base_delay,
    }

    # Fetch Intercom conversation metadata when Intercom token is configured.
    _fetch_intercom_conversation(tenant_config, ticket, **http_kwargs)
    sentry_issues = _fetch_sentry_issues(tenant_config, ticket, **http_kwargs)
    github_deploys = _fetch_github_deployments(tenant_config, ticket, **http_kwargs)

    row_count = max(len(sentry_issues), len(github_deploys))
    if row_count == 0:
        return [empty_signal_row()]

    rows: list[dict[str, Any]] = []
    for idx in range(row_count):
        row = empty_signal_row()
        if idx < len(sentry_issues):
            row.update(sentry_issues[idx])
        if idx < len(github_deploys):
            row.update(github_deploys[idx])
        # Direct adapters do not claim Slack or Linear in live mode.
        row["slack_thread_ts"] = None
        row["slack_message"] = None
        row["slack_author"] = None
        row["slack_channel"] = None
        row["linear_issue_id"] = None
        row["linear_title"] = None
        row["linear_status"] = None
        row["linear_assignee"] = None
        rows.append(row)

    return rows


def check_tenant_sources_health(tenant_config: TenantConfig | None) -> dict[str, Any]:
    """Report live direct-adapter source readiness without claiming Slack or Linear."""
    if tenant_config is None:
        return {
            "available_sources": [],
            "count": 0,
            "healthy": False,
        }

    available: list[str] = []
    if tenant_config.intercom_token:
        available.append("intercom")
    if tenant_config.sentry_token and tenant_config.sentry_org:
        available.append("sentry")
    if tenant_config.github_token and tenant_config.github_repo:
        available.append("github")

    count = len(available)
    return {
        "available_sources": available,
        "count": count,
        "healthy": count >= 2,
    }


__all__ = [
    "DEFAULT_HTTP_TIMEOUT_SECONDS",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BASE_DELAY_SECONDS",
    "MAX_RESPONSE_BYTES",
    "SIGNAL_COLUMNS",
    "SUPPORTED_SIGNAL_ADAPTERS",
    "TenantConfig",
    "TenantConfigurationError",
    "TenantProviderError",
    "check_tenant_sources_health",
    "empty_signal_row",
    "fetch_signal_rows",
    "load_tenant_config",
]
