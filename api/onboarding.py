"""Tenant onboarding, provider credential validation, and secret management API."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from auth.audit import record_audit_event
from auth.dependencies import AuthenticatedSession, require_csrf, require_session
from auth.rate_limit import get_client_ip
from db.control import get_control_session
from tenants.errors import TenantNotFoundError
from tenants.secrets import (
    SUPPORTED_LLM_PROVIDERS,
    InvalidSecretProviderError,
    InvalidTenantSettingsError,
    SecretDecryptionError,
    SecretMasterKeyError,
    delete_tenant_secret,
    get_tenant_provider_settings,
    list_tenant_secrets,
    load_master_key,
    redact_secret_value,
    save_tenant_secret,
    update_tenant_provider_settings,
    validate_github_repo,
    validate_llm_base_url,
    validate_provider_settings_patch,
    validate_secret_provider,
    validate_sentry_org,
)

logger = logging.getLogger("nexus.onboarding.api")

router = APIRouter(prefix="/onboarding", tags=["onboarding"])

_VALIDATION_TIMEOUT_SECONDS = 10.0
_MAX_RESPONSE_BYTES = 65_536
_MIN_WEBHOOK_SECRET_LENGTH = 16
_ORDERED_PROVIDERS: tuple[str, ...] = (
    "llm",
    "intercom",
    "sentry",
    "github",
    "intercom_webhook",
    "slack",
)
_CORE_PIPELINE_PROVIDERS: frozenset[str] = frozenset(
    {"llm", "intercom", "sentry", "github"}
)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
INTERCOM_ME_URL = "https://api.intercom.io/me"
SENTRY_ORG_URL_TEMPLATE = "https://sentry.io/api/0/organizations/{sentry_org}/"
GITHUB_REPO_URL_TEMPLATE = "https://api.github.com/repos/{github_repo}"
SLACK_AUTH_TEST_URL = "https://slack.com/api/auth.test"

# Optional test transport override for deterministic credential validation tests.
_http_transport: httpx.AsyncBaseTransport | None = None


@dataclass(frozen=True)
class ProviderValidationResult:
    """Structured non-secret result returned by provider credential validators."""

    ok: bool
    provider: str
    detail: str
    metadata: dict[str, Any] = field(default_factory=dict)
    status_code: int | None = None


class SecretSubmissionRequest(BaseModel):
    secret: str = Field(..., min_length=1, max_length=4096)
    llm_provider: str | None = Field(default=None, max_length=64)
    llm_model: str | None = Field(default=None, max_length=200)
    llm_base_url: str | None = Field(default=None, max_length=512)
    sentry_org: str | None = Field(default=None, max_length=128)
    github_repo: str | None = Field(default=None, max_length=200)
    intercom_workspace_id: str | None = Field(default=None, max_length=128)
    slack_channel: str | None = Field(default=None, max_length=128)


def _safe_metadata(metadata: dict[str, Any], *secrets: str | None) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, str):
            cleaned[key] = redact_secret_value(value, *secrets)
        elif isinstance(value, (bool, int, float)):
            cleaned[key] = value
    return cleaned


async def _bounded_http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """Execute a short-timeout outbound HTTP request with bounded response body reading."""
    effective_transport = transport if transport is not None else _http_transport
    client_kwargs: dict[str, Any] = {
        "timeout": _VALIDATION_TIMEOUT_SECONDS,
        "follow_redirects": False,
    }
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        async with client.stream(
            method,
            url,
            headers=headers,
            json=json_body,
        ) as response:
            chunks: list[bytes] = []
            total_bytes = 0
            truncated = False
            async for chunk in response.aiter_bytes():
                remaining = _MAX_RESPONSE_BYTES - total_bytes
                if remaining <= 0:
                    truncated = True
                    break
                if len(chunk) > remaining:
                    chunks.append(chunk[:remaining])
                    total_bytes += remaining
                    truncated = True
                    break
                chunks.append(chunk)
                total_bytes += len(chunk)

            raw_body = b"".join(chunks)
            parsed_json: dict[str, Any] | None = None
            if raw_body and not truncated:
                try:
                    decoded = json.loads(raw_body.decode("utf-8", errors="replace"))
                    if isinstance(decoded, dict):
                        parsed_json = decoded
                except ValueError:
                    parsed_json = None
            return response.status_code, parsed_json


async def validate_llm_credential(
    provider_type: str,
    api_key: str,
    model: str,
    base_url: str | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderValidationResult:
    """Validate an Anthropic, OpenRouter, or OpenAI-compatible LLM credential."""
    normalized_type = (provider_type or "").strip().lower()
    if normalized_type not in SUPPORTED_LLM_PROVIDERS:
        return ProviderValidationResult(
            ok=False,
            provider="llm",
            detail="llm_provider must be one of: anthropic, openrouter, openai_compatible",
        )

    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        return ProviderValidationResult(
            ok=False,
            provider="llm",
            detail="LLM API key is required",
        )

    cleaned_model = (model or "").strip()
    if not cleaned_model:
        return ProviderValidationResult(
            ok=False,
            provider="llm",
            detail="llm_model is required to validate LLM credentials",
        )

    normalized_base_url: str | None = None
    if normalized_type == "anthropic":
        url = ANTHROPIC_MESSAGES_URL
        headers = {
            "x-api-key": cleaned_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body: dict[str, Any] = {
            "model": cleaned_model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    elif normalized_type == "openrouter":
        url = OPENROUTER_CHAT_URL
        headers = {
            "Authorization": f"Bearer {cleaned_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {
            "model": cleaned_model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    else:
        if not base_url or not base_url.strip():
            return ProviderValidationResult(
                ok=False,
                provider="llm",
                detail="llm_base_url is required for openai_compatible providers",
            )
        try:
            normalized_base_url = validate_llm_base_url(base_url)
        except InvalidTenantSettingsError as exc:
            return ProviderValidationResult(
                ok=False,
                provider="llm",
                detail=redact_secret_value(str(exc), cleaned_key),
            )
        url = f"{normalized_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {cleaned_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {
            "model": cleaned_model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }

    try:
        status_code, _ = await _bounded_http_request(
            "POST",
            url,
            headers=headers,
            json_body=body,
            transport=transport,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "onboarding_validation_network_error provider=llm llm_provider=%s error=%s",
            normalized_type,
            type(exc).__name__,
        )
        return ProviderValidationResult(
            ok=False,
            provider="llm",
            detail=redact_secret_value(
                f"Failed to contact LLM provider ({type(exc).__name__})",
                cleaned_key,
            ),
        )

    if 200 <= status_code < 300:
        meta: dict[str, Any] = {
            "llm_provider": normalized_type,
            "llm_model": cleaned_model,
        }
        if normalized_base_url:
            meta["llm_base_url"] = normalized_base_url
        return ProviderValidationResult(
            ok=True,
            provider="llm",
            detail="LLM credentials verified",
            metadata=_safe_metadata(meta, cleaned_key),
            status_code=status_code,
        )

    if status_code in (401, 403):
        detail = f"LLM provider rejected credentials (HTTP {status_code})"
    else:
        detail = f"LLM provider validation failed (HTTP {status_code})"

    logger.info(
        "onboarding_validation_rejected provider=llm llm_provider=%s status=%s",
        normalized_type,
        status_code,
    )
    return ProviderValidationResult(
        ok=False,
        provider="llm",
        detail=redact_secret_value(detail, cleaned_key),
        status_code=status_code,
    )


async def validate_intercom_credential(
    access_token: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderValidationResult:
    """Validate an Intercom access token via GET /me."""
    cleaned_token = (access_token or "").strip()
    if not cleaned_token:
        return ProviderValidationResult(
            ok=False,
            provider="intercom",
            detail="Intercom access token is required",
        )

    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/json",
    }

    try:
        status_code, payload = await _bounded_http_request(
            "GET",
            INTERCOM_ME_URL,
            headers=headers,
            transport=transport,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "onboarding_validation_network_error provider=intercom error=%s",
            type(exc).__name__,
        )
        return ProviderValidationResult(
            ok=False,
            provider="intercom",
            detail=redact_secret_value(
                f"Failed to contact Intercom ({type(exc).__name__})",
                cleaned_token,
            ),
        )

    if 200 <= status_code < 300:
        app_info = payload.get("app") if isinstance(payload, dict) else None
        workspace_id = (
            app_info.get("id_code")
            if isinstance(app_info, dict) and isinstance(app_info.get("id_code"), str)
            else None
        )
        workspace_name = (
            app_info.get("name")
            if isinstance(app_info, dict) and isinstance(app_info.get("name"), str)
            else None
        )
        return ProviderValidationResult(
            ok=True,
            provider="intercom",
            detail="Intercom credentials verified",
            metadata=_safe_metadata(
                {
                    "workspace_id": workspace_id,
                    "workspace_name": workspace_name,
                },
                cleaned_token,
            ),
            status_code=status_code,
        )

    detail = (
        f"Intercom rejected credentials (HTTP {status_code})"
        if status_code in (401, 403)
        else f"Intercom validation failed (HTTP {status_code})"
    )
    logger.info(
        "onboarding_validation_rejected provider=intercom status=%s",
        status_code,
    )
    return ProviderValidationResult(
        ok=False,
        provider="intercom",
        detail=redact_secret_value(detail, cleaned_token),
        status_code=status_code,
    )


async def validate_sentry_credential(
    auth_token: str,
    sentry_org: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderValidationResult:
    """Validate a Sentry auth token against the configured Sentry organization."""
    cleaned_token = (auth_token or "").strip()
    if not cleaned_token:
        return ProviderValidationResult(
            ok=False,
            provider="sentry",
            detail="Sentry auth token is required",
        )

    try:
        validated_org = validate_sentry_org(sentry_org)
    except InvalidTenantSettingsError as exc:
        return ProviderValidationResult(
            ok=False,
            provider="sentry",
            detail=redact_secret_value(str(exc), cleaned_token),
        )

    url = SENTRY_ORG_URL_TEMPLATE.format(sentry_org=validated_org)
    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/json",
    }

    try:
        status_code, payload = await _bounded_http_request(
            "GET",
            url,
            headers=headers,
            transport=transport,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "onboarding_validation_network_error provider=sentry error=%s",
            type(exc).__name__,
        )
        return ProviderValidationResult(
            ok=False,
            provider="sentry",
            detail=redact_secret_value(
                f"Failed to contact Sentry ({type(exc).__name__})",
                cleaned_token,
            ),
        )

    if 200 <= status_code < 300:
        org_slug = (
            payload.get("slug")
            if isinstance(payload, dict) and isinstance(payload.get("slug"), str)
            else validated_org
        )
        org_name = (
            payload.get("name")
            if isinstance(payload, dict) and isinstance(payload.get("name"), str)
            else None
        )
        return ProviderValidationResult(
            ok=True,
            provider="sentry",
            detail="Sentry credentials verified",
            metadata=_safe_metadata(
                {"sentry_org": org_slug, "org_name": org_name},
                cleaned_token,
            ),
            status_code=status_code,
        )

    detail = (
        f"Sentry rejected credentials (HTTP {status_code})"
        if status_code in (401, 403)
        else f"Sentry validation failed (HTTP {status_code})"
    )
    logger.info(
        "onboarding_validation_rejected provider=sentry status=%s",
        status_code,
    )
    return ProviderValidationResult(
        ok=False,
        provider="sentry",
        detail=redact_secret_value(detail, cleaned_token),
        status_code=status_code,
    )


async def validate_github_credential(
    token: str,
    github_repo: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderValidationResult:
    """Validate a GitHub token against the configured owner/repo repository."""
    cleaned_token = (token or "").strip()
    if not cleaned_token:
        return ProviderValidationResult(
            ok=False,
            provider="github",
            detail="GitHub token is required",
        )

    try:
        validated_repo = validate_github_repo(github_repo)
    except InvalidTenantSettingsError as exc:
        return ProviderValidationResult(
            ok=False,
            provider="github",
            detail=redact_secret_value(str(exc), cleaned_token),
        )

    url = GITHUB_REPO_URL_TEMPLATE.format(github_repo=validated_repo)
    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        status_code, payload = await _bounded_http_request(
            "GET",
            url,
            headers=headers,
            transport=transport,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "onboarding_validation_network_error provider=github error=%s",
            type(exc).__name__,
        )
        return ProviderValidationResult(
            ok=False,
            provider="github",
            detail=redact_secret_value(
                f"Failed to contact GitHub ({type(exc).__name__})",
                cleaned_token,
            ),
        )

    if 200 <= status_code < 300:
        full_name = (
            payload.get("full_name")
            if isinstance(payload, dict) and isinstance(payload.get("full_name"), str)
            else validated_repo
        )
        is_private = (
            payload.get("private")
            if isinstance(payload, dict) and isinstance(payload.get("private"), bool)
            else None
        )
        return ProviderValidationResult(
            ok=True,
            provider="github",
            detail="GitHub credentials verified",
            metadata=_safe_metadata(
                {"github_repo": full_name, "private": is_private},
                cleaned_token,
            ),
            status_code=status_code,
        )

    detail = (
        f"GitHub rejected credentials (HTTP {status_code})"
        if status_code in (401, 403)
        else f"GitHub validation failed (HTTP {status_code})"
    )
    logger.info(
        "onboarding_validation_rejected provider=github status=%s",
        status_code,
    )
    return ProviderValidationResult(
        ok=False,
        provider="github",
        detail=redact_secret_value(detail, cleaned_token),
        status_code=status_code,
    )


def _validate_intercom_webhook_secret(secret: str) -> ProviderValidationResult:
    cleaned = (secret or "").strip()
    if len(cleaned) < _MIN_WEBHOOK_SECRET_LENGTH:
        return ProviderValidationResult(
            ok=False,
            provider="intercom_webhook",
            detail=(
                f"Intercom webhook signing secret must be at least "
                f"{_MIN_WEBHOOK_SECRET_LENGTH} characters"
            ),
        )
    return ProviderValidationResult(
        ok=True,
        provider="intercom_webhook",
        detail="Intercom webhook signing secret verified",
        metadata={},
    )


async def validate_slack_credential(
    bot_token: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderValidationResult:
    """Validate a Slack bot token via Slack auth.test."""
    cleaned_token = (bot_token or "").strip()
    if not cleaned_token:
        return ProviderValidationResult(
            ok=False,
            provider="slack",
            detail="Slack bot token is required",
        )

    headers = {
        "Authorization": f"Bearer {cleaned_token}",
        "Accept": "application/json",
    }
    try:
        status_code, payload = await _bounded_http_request(
            "POST",
            SLACK_AUTH_TEST_URL,
            headers=headers,
            transport=transport,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "onboarding_validation_network_error provider=slack error=%s",
            type(exc).__name__,
        )
        return ProviderValidationResult(
            ok=False,
            provider="slack",
            detail=redact_secret_value(
                f"Unable to reach Slack for credential validation ({type(exc).__name__})",
                cleaned_token,
            ),
        )

    if status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        metadata: dict[str, Any] = {}
        for key in ("team", "team_id", "bot_id", "user_id"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                metadata[key] = val.strip()
        return ProviderValidationResult(
            ok=True,
            provider="slack",
            detail="Slack credentials verified",
            metadata=_safe_metadata(metadata, cleaned_token),
            status_code=status_code,
        )

    slack_error = (
        str(payload.get("error"))
        if isinstance(payload, dict) and payload.get("error")
        else None
    )
    if status_code == 200 and slack_error:
        detail = f"Slack rejected credentials ({slack_error})"
    elif status_code in (401, 403):
        detail = f"Slack rejected credentials (HTTP {status_code})"
    elif slack_error:
        detail = f"Slack validation failed (HTTP {status_code}: {slack_error})"
    else:
        detail = f"Slack validation failed (HTTP {status_code})"
    logger.info(
        "onboarding_validation_rejected provider=slack status=%s",
        status_code,
    )
    return ProviderValidationResult(
        ok=False,
        provider="slack",
        detail=redact_secret_value(detail, cleaned_token),
        status_code=status_code,
    )


async def _validate_provider_submission(
    provider: str,
    payload: SecretSubmissionRequest,
    existing_settings: dict[str, Any],
) -> tuple[ProviderValidationResult, dict[str, Any]]:
    """Validate credentials for any supported provider and collect non-secret settings updates."""
    settings_patch: dict[str, Any] = {}

    if provider == "llm":
        llm_provider = (
            payload.llm_provider
            if payload.llm_provider is not None
            else existing_settings.get("llm_provider", "")
        )
        llm_model = (
            payload.llm_model
            if payload.llm_model is not None
            else existing_settings.get("llm_model", "")
        )
        llm_base_url = (
            payload.llm_base_url
            if payload.llm_base_url is not None
            else existing_settings.get("llm_base_url")
        )
        result = await validate_llm_credential(
            llm_provider,
            payload.secret,
            llm_model,
            base_url=llm_base_url,
        )
        if result.ok:
            if payload.llm_provider is not None:
                settings_patch["llm_provider"] = payload.llm_provider
            if payload.llm_model is not None:
                settings_patch["llm_model"] = payload.llm_model
            if payload.llm_base_url is not None:
                settings_patch["llm_base_url"] = payload.llm_base_url
        return result, settings_patch

    if provider == "intercom":
        result = await validate_intercom_credential(payload.secret)
        if result.ok:
            if payload.intercom_workspace_id is not None:
                settings_patch["intercom_workspace_id"] = payload.intercom_workspace_id
            elif (
                isinstance(result.metadata.get("workspace_id"), str)
                and result.metadata["workspace_id"]
                and not existing_settings.get("intercom_workspace_id")
            ):
                candidate_ws = result.metadata["workspace_id"]
                try:
                    validate_provider_settings_patch(
                        {"intercom_workspace_id": candidate_ws}
                    )
                except InvalidTenantSettingsError:
                    pass
                else:
                    settings_patch["intercom_workspace_id"] = candidate_ws
        return result, settings_patch

    if provider == "sentry":
        sentry_org = (
            payload.sentry_org
            if payload.sentry_org is not None
            else existing_settings.get("sentry_org", "")
        )
        result = await validate_sentry_credential(payload.secret, sentry_org)
        if result.ok and payload.sentry_org is not None:
            settings_patch["sentry_org"] = payload.sentry_org
        return result, settings_patch

    if provider == "github":
        github_repo = (
            payload.github_repo
            if payload.github_repo is not None
            else existing_settings.get("github_repo", "")
        )
        result = await validate_github_credential(payload.secret, github_repo)
        if result.ok and payload.github_repo is not None:
            settings_patch["github_repo"] = payload.github_repo
        return result, settings_patch

    if provider == "intercom_webhook":
        return _validate_intercom_webhook_secret(payload.secret), settings_patch

    if provider == "slack":
        result = await validate_slack_credential(payload.secret)
        if result.ok and payload.slack_channel is not None:
            settings_patch["slack_channel"] = payload.slack_channel
        return result, settings_patch

    raise InvalidSecretProviderError(f"Unsupported secret provider: {provider!r}")


def _is_ready_for_pipeline(
    configured_providers: set[str],
    tenant_settings: dict[str, Any],
) -> bool:
    if not _CORE_PIPELINE_PROVIDERS.issubset(configured_providers):
        return False

    llm_provider = tenant_settings.get("llm_provider")
    if llm_provider not in SUPPORTED_LLM_PROVIDERS:
        return False
    if not tenant_settings.get("llm_model"):
        return False
    if llm_provider == "openai_compatible" and not tenant_settings.get("llm_base_url"):
        return False
    if not tenant_settings.get("sentry_org"):
        return False
    if not tenant_settings.get("github_repo"):
        return False
    return True


def _normalize_provider_or_400(provider: str) -> str:
    try:
        return validate_secret_provider(provider)
    except InvalidSecretProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/status")
async def onboarding_status(
    session: AuthenticatedSession = Depends(require_session),
):
    """Return non-secret tenant provider settings and secret configuration metadata."""
    try:
        tenant_settings = get_tenant_provider_settings(session.tenant_id)
        secret_metadata = list_tenant_secrets(session.tenant_id)
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    by_provider = {item.provider: item for item in secret_metadata}
    providers = [
        {
            "provider": provider_name,
            "configured": provider_name in by_provider,
            "key_version": (
                by_provider[provider_name].key_version
                if provider_name in by_provider
                else None
            ),
            "updated_at": (
                by_provider[provider_name].updated_at
                if provider_name in by_provider
                else None
            ),
        }
        for provider_name in _ORDERED_PROVIDERS
    ]

    return {
        "tenant_id": session.tenant_id,
        "tenant_slug": session.tenant_slug,
        "settings": tenant_settings,
        "providers": providers,
        "ready_for_pipeline": _is_ready_for_pipeline(
            set(by_provider.keys()),
            tenant_settings,
        ),
    }


@router.put("/settings")
async def update_onboarding_settings(
    payload: dict[str, Any],
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Update validated non-secret provider configuration in tenants.settings_json."""
    try:
        validated_patch = validate_provider_settings_patch(payload)
    except InvalidTenantSettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    client_ip = get_client_ip(request)
    try:
        with get_control_session(immediate=True) as conn:
            updated_settings = update_tenant_provider_settings(
                session.tenant_id,
                validated_patch,
                conn=conn,
            )
            record_audit_event(
                action="tenant.settings_updated",
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="tenant_settings",
                target_id=session.tenant_id,
                detail={"updated_keys": sorted(validated_patch.keys())},
                ip_address=client_ip,
                conn=conn,
            )
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    return {
        "status": "updated",
        "settings": updated_settings,
    }


@router.post("/validate/{provider}")
async def validate_onboarding_provider(
    provider: str,
    payload: SecretSubmissionRequest,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Validate a submitted provider credential without persisting it."""
    normalized_provider = _normalize_provider_or_400(provider)

    try:
        existing_settings = get_tenant_provider_settings(session.tenant_id)
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    result, _ = await _validate_provider_submission(
        normalized_provider,
        payload,
        existing_settings,
    )
    if not result.ok:
        raise HTTPException(
            status_code=400,
            detail=redact_secret_value(result.detail, payload.secret),
        )

    return {
        "valid": True,
        "provider": normalized_provider,
        "detail": redact_secret_value(result.detail, payload.secret),
        "metadata": _safe_metadata(result.metadata, payload.secret),
    }


@router.put("/secrets/{provider}")
async def put_onboarding_secret(
    provider: str,
    payload: SecretSubmissionRequest,
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Validate, encrypt, and persist or rotate a tenant provider secret."""
    normalized_provider = _normalize_provider_or_400(provider)

    # Fail closed immediately if the master key is missing, unreadable, or misconfigured.
    try:
        load_master_key()
    except SecretMasterKeyError as exc:
        logger.error(
            "secret_encryption_unavailable tenant_id=%s provider=%s error=%s",
            session.tenant_id,
            normalized_provider,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Secret encryption service unavailable",
        ) from exc

    try:
        existing_settings = get_tenant_provider_settings(session.tenant_id)
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    result, settings_patch = await _validate_provider_submission(
        normalized_provider,
        payload,
        existing_settings,
    )
    if not result.ok:
        raise HTTPException(
            status_code=400,
            detail=redact_secret_value(result.detail, payload.secret),
        )

    if settings_patch:
        try:
            settings_patch = validate_provider_settings_patch(settings_patch)
        except InvalidTenantSettingsError as exc:
            raise HTTPException(
                status_code=400,
                detail=redact_secret_value(str(exc), payload.secret),
            ) from exc

    cleaned_secret = payload.secret.strip()
    client_ip = get_client_ip(request)
    try:
        with get_control_session(immediate=True) as conn:
            metadata = save_tenant_secret(
                session.tenant_id,
                normalized_provider,
                cleaned_secret,
                conn=conn,
            )
            if settings_patch:
                update_tenant_provider_settings(
                    session.tenant_id,
                    settings_patch,
                    conn=conn,
                )
            audit_action = (
                "tenant.secret_rotated"
                if metadata.key_version > 1
                else "tenant.secret_saved"
            )
            record_audit_event(
                action=audit_action,
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="tenant_secret",
                target_id=normalized_provider,
                detail={
                    "provider": normalized_provider,
                    "key_version": metadata.key_version,
                },
                ip_address=client_ip,
                conn=conn,
            )
    except (SecretMasterKeyError, SecretDecryptionError) as exc:
        logger.error(
            "secret_encryption_unavailable tenant_id=%s provider=%s error=%s",
            session.tenant_id,
            normalized_provider,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Secret encryption service unavailable",
        ) from exc
    except TenantNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tenant not found") from exc

    return {
        "status": "rotated" if metadata.key_version > 1 else "saved",
        "provider": metadata.provider,
        "configured": True,
        "key_version": metadata.key_version,
        "created_at": metadata.created_at,
        "updated_at": metadata.updated_at,
        "metadata": _safe_metadata(result.metadata, payload.secret),
    }


@router.delete("/secrets/{provider}")
async def delete_onboarding_secret(
    provider: str,
    request: Request,
    session: AuthenticatedSession = Depends(require_csrf),
):
    """Delete an encrypted provider secret for the authenticated tenant."""
    normalized_provider = _normalize_provider_or_400(provider)
    client_ip = get_client_ip(request)

    with get_control_session(immediate=True) as conn:
        deleted = delete_tenant_secret(
            session.tenant_id,
            normalized_provider,
            conn=conn,
        )
        if deleted:
            record_audit_event(
                action="tenant.secret_deleted",
                actor_type="user",
                actor_id=session.user_id,
                tenant_id=session.tenant_id,
                target_type="tenant_secret",
                target_id=normalized_provider,
                detail={"provider": normalized_provider},
                ip_address=client_ip,
                conn=conn,
            )

    return {
        "status": "deleted" if deleted else "not_configured",
        "provider": normalized_provider,
        "deleted": deleted,
    }
