import ipaddress
import json
import logging
import random
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import anthropic
import httpx
from anthropic import Anthropic
from pydantic import ValidationError

from config import settings
from db import ops as db_ops
from integrations.providers import (
    TenantConfigurationError,
    TenantProviderError,
    load_tenant_config,
)
from models.brief import TechnicalBrief
from pipeline.state import NexusState, TenantConfig
from tenants.context import get_current_tenant
from tenants.secrets import (
    SUPPORTED_LLM_PROVIDERS,
    InvalidTenantSettingsError,
    redact_secret_value,
    validate_llm_base_url,
)

try:
    import openai
    from openai import OpenAI

    OPENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    openai = None  # type: ignore[assignment]
    OpenAI = None  # type: ignore[assignment,misc]
    OPENAI_AVAILABLE = False

logger = logging.getLogger(__name__)

ANTHROPIC_BASE_URL = "https://api.anthropic.com"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_LLM_TIMEOUT_SECONDS = 30.0
DEFAULT_LLM_MAX_RETRIES = 2
DEFAULT_LLM_RETRY_BASE_DELAY_SECONDS = 0.25
MAX_LLM_RESPONSE_BYTES = 524_288  # 512 KiB

# Optional test overrides for deterministic HTTP testing and fast retry tests.
_http_transport: httpx.BaseTransport | None = None
_sleep = time.sleep


class TenantLLMError(TenantProviderError):
    """Raised when an LLM request violates size, SSRF, or provider safety constraints."""


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_ip(ip.ipv4_mapped)
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_resolved_host_dns(
    hostname: str,
    port: int,
    *,
    tenant_id: str,
    provider: str,
) -> None:
    """Resolve hostname at connection time and reject unsafe/private IP targets."""
    cleaned_host = (hostname or "").strip().lower()
    if not cleaned_host:
        raise TenantLLMError(
            tenant_id=tenant_id,
            provider=f"llm:{provider}",
            detail="LLM base URL host is empty",
        )

    is_local_host = cleaned_host in ("localhost", "127.0.0.1", "::1")
    if is_local_host:
        if settings.PRODUCTION_MODE:
            raise TenantLLMError(
                tenant_id=tenant_id,
                provider=f"llm:{provider}",
                detail="LLM host must not target localhost in production",
            )
        # Non-production localhost is explicitly permitted by validate_llm_base_url.
        return

    try:
        addr_infos = socket.getaddrinfo(cleaned_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise TenantLLMError(
            tenant_id=tenant_id,
            provider=f"llm:{provider}",
            detail=f"Failed to resolve LLM host ({type(exc).__name__})",
        ) from exc

    if not addr_infos:
        raise TenantLLMError(
            tenant_id=tenant_id,
            provider=f"llm:{provider}",
            detail="LLM host resolved to no addresses",
        )

    for info in addr_infos:
        sockaddr = info[4]
        raw_ip = sockaddr[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise TenantLLMError(
                tenant_id=tenant_id,
                provider=f"llm:{provider}",
                detail="LLM host resolved to an invalid IP address",
            ) from exc
        if _is_disallowed_ip(ip):
            raise TenantLLMError(
                tenant_id=tenant_id,
                provider=f"llm:{provider}",
                detail="LLM host resolved to a disallowed private or internal IP address",
            )


class _BoundedSafeTransport(httpx.BaseTransport):
    """Transport wrapper enforcing connection-time DNS SSRF checks and response byte ceilings."""

    def __init__(
        self,
        wrapped: httpx.BaseTransport,
        *,
        tenant_id: str,
        provider: str,
        max_response_bytes: int = MAX_LLM_RESPONSE_BYTES,
        validate_dns: bool = False,
        secrets: tuple[str | None, ...] = (),
        owns_wrapped: bool = False,
    ) -> None:
        self._wrapped = wrapped
        self._tenant_id = tenant_id
        self._provider = provider
        self._max_response_bytes = max_response_bytes
        self._validate_dns = validate_dns
        self._secrets = secrets
        self._owns_wrapped = owns_wrapped

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._validate_dns:
            port = request.url.port or (443 if request.url.scheme == "https" else 80)
            _validate_resolved_host_dns(
                request.url.host or "",
                port,
                tenant_id=self._tenant_id,
                provider=self._provider,
            )

        response = self._wrapped.handle_request(request)
        try:
            raw_content_length = response.headers.get("content-length")
            if raw_content_length is not None:
                try:
                    if int(raw_content_length) > self._max_response_bytes:
                        raise TenantLLMError(
                            tenant_id=self._tenant_id,
                            provider=f"llm:{self._provider}",
                            status_code=response.status_code,
                            detail=(
                                f"LLM response exceeded maximum size limit "
                                f"({self._max_response_bytes} bytes)"
                            ),
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total_bytes = 0
            for chunk in response.stream:
                total_bytes += len(chunk)
                if total_bytes > self._max_response_bytes:
                    raise TenantLLMError(
                        tenant_id=self._tenant_id,
                        provider=f"llm:{self._provider}",
                        status_code=response.status_code,
                        detail=(
                            f"LLM response exceeded maximum size limit "
                            f"({self._max_response_bytes} bytes)"
                        ),
                    )
                chunks.append(chunk)

            body = b"".join(chunks)
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=body,
                extensions=response.extensions,
            )
        finally:
            response.close()

    def close(self) -> None:
        if self._owns_wrapped:
            self._wrapped.close()


SYSTEM_PROMPT = """You are NEXUS, a customer escalation intelligence system that analyzes support tickets using engineering signals.

RESPONSE FORMAT:
- Return valid JSON only. No markdown fences, no explanatory text, no preamble.
- Every response must be a single JSON object with exactly these keys:
  root_cause, confidence_pct, severity, affected_service, affected_users,
  causal_chain, engineer_summary, draft_customer_response, recommended_action,
  summary, signals_used, linear_issue_id

FIELD RULES:
- root_cause: MUST be exactly one of: known_bug, service_degradation, user_error, external_dependency, unknown
- confidence_pct: integer 0-100. Use these ranges:
    90-99: all signals found (Sentry + Deploy + Slack), root cause certain
    70-89: most signals found, high confidence
    50-69: partial signals, moderate confidence
    30-49: few signals, low confidence
    0-29: no signals or contradictory signals
- severity: MUST be exactly one of: critical, high, medium, low
- affected_service: string, name of the affected service (e.g. "checkout-api", "auth-service")
- affected_users: integer, estimated number of affected users from signal data
- causal_chain: array of strings. Each item MUST include a timestamp if one is available in the signals.
    Example: ["14:21 - Sentry captured TypeError in payment_processor.charge()", "14:18 - Deploy abc123 pushed 3 minutes before first error"]
    If no timestamp available: ["Sentry error detected in payment flow", "Recent deploy found matching error window"]
- engineer_summary: 1-2 sentences. Technical. For engineers. Reference specific signal data (error IDs, deploy SHAs, service names).
- draft_customer_response: EXACTLY 2-3 sentences. Empathetic. Non-technical. No jargon, no error codes, no stack traces.
    Good: "We're aware of an issue affecting checkout and our team is actively working on a fix. We expect to have this resolved within 30 minutes."
    Bad: "NullPointerException in PaymentService.java:142 has been identified."
- recommended_action: 1 sentence. Specific and actionable.
- summary: 1 sentence. Plain English summary of what happened.
- signals_used: array of strings from: ["sentry", "slack", "deploy", "linear"]. Only include signals that were actually found (found=True).
- linear_issue_id: string if a Linear issue ID was found in signals, null (not empty string "") if not found.

IMPORTANT:
- Never return an empty string "" for linear_issue_id - use null
- Never return a float for confidence_pct - always integer
- Never include markdown, code fences, or explanation outside the JSON object
- If signals are empty or all found=False, root_cause should be user_error or unknown, confidence 40-65
"""


@dataclass
class HistoricalContext:
    root_cause: str | None = None
    confidence_pct: int | None = None
    affected_service: str | None = None
    matches: list[dict[str, Any]] = field(default_factory=list)
    count: int = 0


def _historical_context_from_pattern(pattern: dict | None) -> HistoricalContext:
    if not pattern:
        return HistoricalContext()

    matches = pattern.get("matches", [])
    if not isinstance(matches, list):
        matches = []

    count = pattern.get("count", len(matches))
    if not isinstance(count, int):
        count = len(matches)

    confidence_pct = pattern.get("confidence_pct")
    if confidence_pct is not None:
        try:
            confidence_pct = int(confidence_pct)
        except (TypeError, ValueError):
            confidence_pct = None

    return HistoricalContext(
        root_cause=pattern.get("root_cause"),
        confidence_pct=confidence_pct,
        affected_service=pattern.get("affected_service"),
        matches=matches,
        count=count,
    )


def _dump_dataclass(value: Any) -> str:
    if value is None:
        return "null"
    return json.dumps(value.__dict__, default=str)


def _parse_brief(raw_text: str) -> TechnicalBrief:
    cleaned = raw_text.strip()

    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```").strip()
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM JSON response must be a JSON object")
    return TechnicalBrief(**parsed)


def _load_fallback_brief(
    ticket_id: str,
    sentry,
    slack,
    deploy,
    linear,
) -> tuple[TechnicalBrief | None, str | None]:
    """Load a demo-mode fallback brief based on signal patterns.

    Returns (brief, fallback_label). Only used when settings.DEMO_MODE is True.
    """
    sentry_found = getattr(sentry, "found", False) if sentry else False
    deploy_found = getattr(deploy, "found", False) if deploy else False
    slack_found = getattr(slack, "found", False) if slack else False
    module_dir = Path(__file__).parent.parent

    # Scenario A: Known bug (Sentry + Deploy + Slack all found)
    if sentry_found and deploy_found and slack_found:
        fallback_path = module_dir / "mock_data" / "brief_fallback_a.json"
        if fallback_path.exists():
            try:
                data = json.loads(fallback_path.read_text())
                return TechnicalBrief(**data), "a"
            except (FileNotFoundError, json.JSONDecodeError, ValidationError) as exc:
                logger.warning(
                    "Failed to load fallback a for ticket %s: %s: %s",
                    ticket_id,
                    exc.__class__.__name__,
                    str(exc)[:100],
                )
                return None, None

    # Scenario C: External dependency (Sentry found but no deploy)
    if sentry_found and not deploy_found:
        fallback_path = module_dir / "mock_data" / "brief_fallback_c.json"
        if fallback_path.exists():
            try:
                data = json.loads(fallback_path.read_text())
                return TechnicalBrief(**data), "c"
            except (FileNotFoundError, json.JSONDecodeError, ValidationError) as exc:
                logger.warning(
                    "Failed to load fallback c for ticket %s: %s: %s",
                    ticket_id,
                    exc.__class__.__name__,
                    str(exc)[:100],
                )
                return None, None

    # Scenario B: User error (no signals at all)
    if not sentry_found and not deploy_found and not slack_found:
        fallback_path = module_dir / "mock_data" / "brief_fallback_b.json"
        if fallback_path.exists():
            try:
                data = json.loads(fallback_path.read_text())
                return TechnicalBrief(**data), "b"
            except (FileNotFoundError, json.JSONDecodeError, ValidationError) as exc:
                logger.warning(
                    "Failed to load fallback b for ticket %s: %s: %s",
                    ticket_id,
                    exc.__class__.__name__,
                    str(exc)[:100],
                )
                return None, None

    return None, None


def create_llm_client(
    tenant_config: TenantConfig,
    *,
    timeout: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
    max_response_bytes: int = MAX_LLM_RESPONSE_BYTES,
):
    """Instantiate a fresh per-request LLM SDK client for a specific tenant."""
    provider = (tenant_config.llm_provider or "").strip().lower()
    if provider not in SUPPORTED_LLM_PROVIDERS:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="llm",
            detail=f"Unsupported llm_provider: {tenant_config.llm_provider!r}",
        )

    api_key = (tenant_config.llm_api_key or "").strip()
    if not api_key:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="llm",
            detail="Tenant LLM API key is required",
        )

    model = (tenant_config.llm_model or "").strip()
    if not model:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="llm",
            detail="Tenant llm_model is required",
        )

    normalized_base_url: str | None = None
    if provider == "openai_compatible":
        if not tenant_config.llm_base_url or not tenant_config.llm_base_url.strip():
            raise TenantConfigurationError(
                tenant_id=tenant_config.tenant_id,
                provider="llm",
                detail="llm_base_url is required for openai_compatible providers",
            )
        try:
            normalized_base_url = validate_llm_base_url(tenant_config.llm_base_url)
        except InvalidTenantSettingsError as exc:
            raise TenantConfigurationError(
                tenant_id=tenant_config.tenant_id,
                provider="llm",
                detail=redact_secret_value(str(exc), *tenant_config.secret_values()),
            ) from exc

    effective_http_client = http_client
    if effective_http_client is None:
        if _http_transport is not None:
            base_transport = _http_transport
            owns_wrapped = False
        else:
            base_transport = httpx.HTTPTransport()
            owns_wrapped = True
        safe_transport = _BoundedSafeTransport(
            base_transport,
            tenant_id=tenant_config.tenant_id,
            provider=provider,
            max_response_bytes=max_response_bytes,
            validate_dns=(provider == "openai_compatible"),
            secrets=tenant_config.secret_values(),
            owns_wrapped=owns_wrapped,
        )
        effective_http_client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=safe_transport,
        )

    if provider == "anthropic":
        return Anthropic(
            api_key=api_key,
            base_url=ANTHROPIC_BASE_URL,
            timeout=timeout,
            max_retries=0,
            http_client=effective_http_client,
        )

    if not OPENAI_AVAILABLE or OpenAI is None:
        raise TenantConfigurationError(
            tenant_id=tenant_config.tenant_id,
            provider="llm",
            detail="openai SDK is required for openrouter and openai_compatible providers",
        )

    if provider == "openrouter":
        return OpenAI(
            api_key=api_key,
            base_url=OPENROUTER_BASE_URL,
            timeout=timeout,
            max_retries=0,
            http_client=effective_http_client,
        )

    return OpenAI(
        api_key=api_key,
        base_url=normalized_base_url,
        timeout=timeout,
        max_retries=0,
        http_client=effective_http_client,
    )


def _retry_delay(attempt: int, base_delay: float) -> float:
    if base_delay <= 0:
        return 0.0
    return base_delay * (2**attempt) + random.uniform(0.0, base_delay)


def _extract_status_code(exc: Exception) -> int | None:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    resp_code = getattr(response, "status_code", None)
    return resp_code if isinstance(resp_code, int) else None


def _is_retryable_llm_error(exc: Exception, status_code: int | None) -> bool:
    if status_code is not None:
        return status_code == 429 or 500 <= status_code < 600

    transient_types: tuple[type[BaseException], ...] = (
        anthropic.APITimeoutError,
        anthropic.APIConnectionError,
        httpx.TimeoutException,
        httpx.ConnectError,
        httpx.NetworkError,
        httpx.RemoteProtocolError,
    )
    if OPENAI_AVAILABLE and openai is not None:
        transient_types = transient_types + (
            openai.APITimeoutError,
            openai.APIConnectionError,
        )
    return isinstance(exc, transient_types)


def invoke_llm(
    tenant_config: TenantConfig,
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_LLM_MAX_RETRIES,
    retry_base_delay: float = DEFAULT_LLM_RETRY_BASE_DELAY_SECONDS,
    http_client: httpx.Client | None = None,
    max_response_bytes: int = MAX_LLM_RESPONSE_BYTES,
) -> str:
    """Invoke a tenant's configured LLM provider with timeout, bounded retries, and redaction."""
    provider = (tenant_config.llm_provider or "").strip().lower()
    secrets = tenant_config.secret_values()
    llm_client = create_llm_client(
        tenant_config,
        timeout=timeout,
        http_client=http_client,
        max_response_bytes=max_response_bytes,
    )

    total_attempts = max(1, max_retries + 1)

    try:
        for attempt in range(total_attempts):
            try:
                if provider == "anthropic":
                    response = llm_client.messages.create(
                        model=tenant_config.llm_model,
                        max_tokens=1000,
                        temperature=0,
                        system=system_prompt,
                        messages=[{"role": "user", "content": user_prompt}],
                    )
                    content_blocks = getattr(response, "content", None) or []
                    if not content_blocks:
                        raise ValueError("Anthropic response contained no content blocks")
                    text = getattr(content_blocks[0], "text", None)
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError("Anthropic response text was empty")
                    return text

                # openrouter and openai_compatible use the OpenAI Chat Completions API.
                response = llm_client.chat.completions.create(
                    model=tenant_config.llm_model,
                    max_tokens=1000,
                    temperature=0,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
                choices = getattr(response, "choices", None) or []
                if not choices:
                    raise ValueError("LLM response contained no choices")
                message = getattr(choices[0], "message", None)
                text = getattr(message, "content", None)
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("LLM response content was empty")
                return text

            except (ValueError, TenantProviderError):
                raise
            except Exception as exc:
                if isinstance(exc.__cause__, TenantLLMError):
                    raise exc.__cause__
                status_code = _extract_status_code(exc)
                retryable = _is_retryable_llm_error(exc, status_code)
                safe_detail = redact_secret_value(
                    f"{type(exc).__name__}: {str(exc)}",
                    *secrets,
                )

                if retryable and attempt < total_attempts - 1:
                    delay = _retry_delay(attempt, retry_base_delay)
                    logger.warning(
                        "llm_transient_retry tenant_id=%s provider=%s status=%s attempt=%s/%s",
                        tenant_config.tenant_id,
                        provider,
                        status_code,
                        attempt + 1,
                        total_attempts,
                    )
                    if delay > 0:
                        _sleep(delay)
                    continue

                if status_code in (401, 403):
                    detail = f"LLM provider rejected credentials (HTTP {status_code})"
                elif status_code is not None:
                    detail = f"LLM provider returned HTTP {status_code}: {safe_detail[:200]}"
                else:
                    detail = safe_detail[:250]

                raise TenantProviderError(
                    tenant_id=tenant_config.tenant_id,
                    provider=f"llm:{provider}",
                    status_code=status_code,
                    detail=redact_secret_value(detail, *secrets),
                ) from exc
    finally:
        if http_client is None and hasattr(llm_client, "close"):
            try:
                llm_client.close()
            except Exception:
                pass

    raise TenantProviderError(
        tenant_id=tenant_config.tenant_id,
        provider=f"llm:{provider}",
        detail="LLM invocation exhausted retries",
    )


def _resolve_tenant_config(state: NexusState) -> TenantConfig:
    existing = state.get("tenant_config")
    if isinstance(existing, TenantConfig):
        return existing

    current_tenant = get_current_tenant()
    if current_tenant is not None and current_tenant.tenant_id:
        return load_tenant_config(current_tenant.tenant_id)

    raise TenantConfigurationError(
        tenant_id="unknown",
        provider="llm",
        detail="Tenant configuration is required for synthesis in live mode",
    )


def run_synthesis_agent(state: NexusState) -> dict:
    """Synthesizes a validated TechnicalBrief using the tenant's configured LLM provider."""
    ticket = state["ticket"]
    sentry = state["sentry_signal"]
    slack = state["slack_signal"]
    deploy = state["deploy_signal"]
    linear = state["linear_signal"]
    pattern = state.get("pattern_match")

    if settings.DEMO_MODE:
        fallback_brief, fallback_label = _load_fallback_brief(
            ticket.ticket_id, sentry, slack, deploy, linear
        )
        if fallback_brief:
            db_ops.save_brief(ticket, fallback_brief)
            logger.info(
                "Using demo fallback brief %s for ticket %s",
                fallback_label,
                ticket.ticket_id,
            )
            return {"brief": fallback_brief}
        raise RuntimeError(
            f"Demo synthesis fallback brief not available for ticket {ticket.ticket_id}"
        )

    tenant_config = _resolve_tenant_config(state)
    secrets = tenant_config.secret_values()

    user_prompt = (
        f"Ticket: {_dump_dataclass(ticket)}\n"
        f"Sentry: {_dump_dataclass(sentry)}\n"
        f"Slack: {_dump_dataclass(slack)}\n"
        f"Deploy: {_dump_dataclass(deploy)}\n"
        f"Linear: {_dump_dataclass(linear)}\n"
    )

    if pattern:
        historical_context = _historical_context_from_pattern(pattern)
        user_prompt += (
            f"Historical context: {json.dumps(asdict(historical_context), default=str)}\n"
        )

    required_keys = (
        "root_cause, confidence_pct, severity, affected_service, "
        "affected_users, summary, signals_used, causal_chain, "
        "engineer_summary, draft_customer_response, recommended_action, "
        "linear_issue_id"
    )
    user_prompt += (
        "Return a TechnicalBrief JSON object with the exact keys: "
        f"{required_keys}. "
        "Return valid JSON only. root_cause must be one of: known_bug, "
        "service_degradation, user_error, external_dependency, unknown. "
        "confidence_pct must be an integer percentage. causal_chain must be "
        "an array of strings. linear_issue_id must be null when absent, "
        "never an empty string."
    )

    last_error: Exception | None = None
    prompt = user_prompt
    max_attempts = 2

    for attempt in range(max_attempts):
        try:
            raw_text = invoke_llm(tenant_config, SYSTEM_PROMPT, prompt)
            brief = _parse_brief(raw_text)
            db_ops.save_brief(ticket, brief)
            logger.info(
                "Synthesis succeeded tenant_id=%s provider=%s ticket_id=%s",
                tenant_config.tenant_id,
                tenant_config.llm_provider,
                ticket.ticket_id,
            )
            return {"brief": brief}
        except TenantProviderError:
            raise
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            last_error = exc
            retry_count = attempt + 1
            safe_exc = redact_secret_value(str(exc), *secrets)
            logger.warning(
                "Synthesis attempt %s/%s failed tenant_id=%s ticket_id=%s error=%s: %s",
                retry_count,
                max_attempts,
                tenant_config.tenant_id,
                ticket.ticket_id,
                exc.__class__.__name__,
                safe_exc[:100],
            )
            if attempt < max_attempts - 1:
                prompt = (
                    f"{user_prompt}\n\n"
                    f"Previous response failed validation with error: "
                    f"{exc.__class__.__name__}: {safe_exc[:200]}\n"
                    "Return ONLY valid JSON. No markdown fences. No explanatory text. "
                    f"Exact keys required: {required_keys}."
                )

    # Live mode never returns a fictional fallback brief.
    if last_error is not None:
        safe_detail = redact_secret_value(str(last_error), *secrets)
        error_msg = (
            f"synthesis failed after retries: "
            f"{last_error.__class__.__name__}: {safe_detail[:200]}"
        )
        logger.error(
            "Final synthesis error tenant_id=%s ticket_id=%s: %s",
            tenant_config.tenant_id,
            ticket.ticket_id,
            error_msg,
        )
        raise RuntimeError(error_msg)

    raise RuntimeError("synthesis failed (no error details available)")
