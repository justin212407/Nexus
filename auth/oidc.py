"""Google and Microsoft OIDC SSO with PKCE (S256), signed flow cookies, and RS256 JWKS verification."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey, RSAPublicNumbers
from fastapi import Response

from config import settings
from tenants.secrets import SecretMasterKeyError, load_master_key

logger = logging.getLogger("nexus.auth.oidc")

SUPPORTED_OIDC_PROVIDERS: tuple[str, ...] = ("google", "microsoft")
OIDC_FLOW_COOKIE_NAME = "__Secure-nexus_oidc_flow"
OIDC_FLOW_TTL_SECONDS = 600
OIDC_ALLOWED_JWT_ALGS: frozenset[str] = frozenset({"RS256"})
OIDC_CLOCK_SKEW_SECONDS = 60
OIDC_HTTP_TIMEOUT_SECONDS = 10.0
OIDC_HTTP_MAX_BYTES = 64 * 1024  # 64 KiB cap
OIDC_JWKS_CACHE_TTL_SECONDS = 300
_MIN_RSA_MODULUS_BITS = 2048

_MS_CONSUMERS_TID = "9188040d-6c67-4c5b-b112-36a304b66dad"
_UUID_PATTERN = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_MS_TENANT_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9.-]{0,127}\Z")
_B64URL_PATTERN = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_EMAIL_PATTERN = re.compile(
    r"\A[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\Z"
)

# Optional test transport override for mocked HTTPS OIDC token/JWKS calls.
_http_transport: httpx.AsyncBaseTransport | None = None

# Short-lived in-memory JWKS cache keyed by jwks_uri -> (expires_monotonic, keys).
_jwks_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class OidcError(Exception):
    """Base exception for OIDC authentication errors."""

    def __init__(self, detail: str, *, status_code: int = 400, reason: str = "oidc_error"):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.reason = reason


class OidcConfigurationError(OidcError):
    """Raised when OIDC or the requested provider is disabled or misconfigured."""

    def __init__(self, detail: str, *, status_code: int = 503):
        super().__init__(detail, status_code=status_code, reason="not_configured")


class OidcFlowError(OidcError):
    """Raised when the OIDC flow cookie, state, or tenant binding is invalid."""

    def __init__(self, detail: str, *, reason: str = "invalid_flow"):
        super().__init__(detail, status_code=400, reason=reason)


class OidcVerificationError(OidcError):
    """Raised when token exchange, JWKS fetch, signature, or claim validation fails."""

    def __init__(self, detail: str, *, status_code: int = 401, reason: str = "invalid_id_token"):
        super().__init__(detail, status_code=status_code, reason=reason)


@dataclass(frozen=True)
class OidcProviderConfig:
    """Resolved endpoints and credentials for a configured OIDC provider."""

    provider: str
    client_id: str
    client_secret: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    scopes: str
    microsoft_tenant: str = ""


@dataclass(frozen=True)
class OidcFlowState:
    """Signed short-lived OIDC authorization flow state stored in an HttpOnly cookie."""

    tenant_id: str
    provider: str
    redirect_uri: str
    pkce_verifier: str
    state: str
    nonce: str
    exp: int


@dataclass(frozen=True)
class VerifiedOidcIdentity:
    """Cryptographically verified OIDC identity extracted from an ID token."""

    provider: str
    subject: str
    email: str
    email_verified: bool
    issuer: str


def clear_jwks_cache() -> None:
    """Clear the in-memory JWKS cache (primarily for tests)."""
    _jwks_cache.clear()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment or not _B64URL_PATTERN.fullmatch(segment):
        raise OidcVerificationError("Malformed base64url segment")
    padded = segment + ("=" * (-len(segment) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise OidcVerificationError("Malformed base64url segment") from exc


def _validate_microsoft_tenant(raw_tenant: str) -> str:
    cleaned = (raw_tenant or "common").strip() or "common"
    if ".." in cleaned or not _MS_TENANT_PATTERN.fullmatch(cleaned):
        raise OidcConfigurationError("Invalid OIDC_MICROSOFT_TENANT configuration")
    return cleaned


def get_provider_config(provider: str) -> OidcProviderConfig:
    """Return provider configuration when OIDC is enabled and credentials are present."""
    normalized = (provider or "").strip().lower()
    if normalized not in SUPPORTED_OIDC_PROVIDERS:
        raise OidcError(
            f"Unsupported OIDC provider: {provider!r}",
            status_code=404,
            reason="unsupported_provider",
        )

    if not settings.OIDC_ENABLED:
        raise OidcConfigurationError("OIDC SSO is not enabled", status_code=503)

    if normalized == "google":
        client_id = settings.OIDC_GOOGLE_CLIENT_ID.strip()
        client_secret = settings.OIDC_GOOGLE_CLIENT_SECRET.strip()
        if not client_id or not client_secret:
            raise OidcConfigurationError("Google OIDC provider is not configured", status_code=503)
        return OidcProviderConfig(
            provider="google",
            client_id=client_id,
            client_secret=client_secret,
            authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            token_endpoint="https://oauth2.googleapis.com/token",
            jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            scopes="openid email profile",
        )

    client_id = settings.OIDC_MICROSOFT_CLIENT_ID.strip()
    client_secret = settings.OIDC_MICROSOFT_CLIENT_SECRET.strip()
    if not client_id or not client_secret:
        raise OidcConfigurationError("Microsoft OIDC provider is not configured", status_code=503)
    ms_tenant = _validate_microsoft_tenant(settings.OIDC_MICROSOFT_TENANT)
    return OidcProviderConfig(
        provider="microsoft",
        client_id=client_id,
        client_secret=client_secret,
        authorization_endpoint=f"https://login.microsoftonline.com/{ms_tenant}/oauth2/v2.0/authorize",
        token_endpoint=f"https://login.microsoftonline.com/{ms_tenant}/oauth2/v2.0/token",
        jwks_uri=f"https://login.microsoftonline.com/{ms_tenant}/discovery/v2.0/keys",
        scopes="openid email profile",
        microsoft_tenant=ms_tenant,
    )


def list_configured_providers() -> list[str]:
    """Return enabled and fully configured OIDC provider identifiers."""
    if not settings.OIDC_ENABLED:
        return []
    configured: list[str] = []
    if settings.OIDC_GOOGLE_CLIENT_ID.strip() and settings.OIDC_GOOGLE_CLIENT_SECRET.strip():
        configured.append("google")
    if settings.OIDC_MICROSOFT_CLIENT_ID.strip() and settings.OIDC_MICROSOFT_CLIENT_SECRET.strip():
        configured.append("microsoft")
    return configured


def _derive_flow_signing_key(provider_config: OidcProviderConfig) -> bytes:
    """Derive a domain-separated HMAC-SHA256 key for signing OIDC flow cookies."""
    master_material: bytes | None = None
    try:
        master_material = load_master_key()
    except SecretMasterKeyError:
        if settings.PRODUCTION_MODE:
            raise OidcConfigurationError(
                "Master key is required for OIDC flow signing in production",
                status_code=503,
            )

    secret_bytes = provider_config.client_secret.encode("utf-8")
    if master_material is not None:
        key_seed = master_material + b":" + secret_bytes
    else:
        key_seed = secret_bytes

    return hmac.new(
        key_seed,
        f"nexus-oidc-flow-cookie:v1:{provider_config.provider}:{provider_config.client_id}".encode(
            "utf-8"
        ),
        hashlib.sha256,
    ).digest()


def create_pkce_pair() -> tuple[str, str]:
    """Generate a RFC 7636 PKCE verifier and S256 code challenge."""
    verifier = secrets.token_urlsafe(64)
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def create_flow_state(
    *,
    tenant_id: str,
    provider_config: OidcProviderConfig,
    redirect_uri: str,
    now: float | None = None,
) -> tuple[OidcFlowState, str, str]:
    """Create PKCE/state/nonce flow state, signed cookie value, and authorization URL."""
    pkce_verifier, pkce_challenge = create_pkce_pair()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    current_ts = int(time.time() if now is None else now)
    flow = OidcFlowState(
        tenant_id=tenant_id,
        provider=provider_config.provider,
        redirect_uri=redirect_uri,
        pkce_verifier=pkce_verifier,
        state=state,
        nonce=nonce,
        exp=current_ts + OIDC_FLOW_TTL_SECONDS,
    )
    signed_cookie = sign_flow_state(flow, provider_config)

    params = {
        "client_id": provider_config.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": provider_config.scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": pkce_challenge,
        "code_challenge_method": "S256",
    }
    if provider_config.provider == "microsoft":
        params["response_mode"] = "query"

    authorization_url = f"{provider_config.authorization_endpoint}?{urlencode(params)}"
    return flow, signed_cookie, authorization_url


def sign_flow_state(flow: OidcFlowState, provider_config: OidcProviderConfig) -> str:
    """Serialize and HMAC-SHA256 sign an OIDC flow state cookie value."""
    payload = {
        "v": 1,
        "tenant_id": flow.tenant_id,
        "provider": flow.provider,
        "redirect_uri": flow.redirect_uri,
        "pkce_verifier": flow.pkce_verifier,
        "state": flow.state,
        "nonce": flow.nonce,
        "exp": int(flow.exp),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    signing_key = _derive_flow_signing_key(provider_config)
    mac = hmac.new(
        signing_key,
        f"v1.{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"v1.{payload_b64}.{_b64url_encode(mac)}"


def verify_flow_cookie(
    raw_cookie: str | None,
    *,
    provider_config: OidcProviderConfig,
    expected_tenant_id: str | None = None,
    expected_state: str | None,
    now: float | None = None,
) -> OidcFlowState:
    """Verify HMAC signature, expiration, provider, optional tenant binding, and state match."""
    if not raw_cookie or not isinstance(raw_cookie, str):
        raise OidcFlowError("Missing OIDC flow cookie", reason="missing_flow_cookie")

    parts = raw_cookie.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise OidcFlowError("Invalid OIDC flow cookie", reason="invalid_flow_cookie")

    _, payload_b64, sig_b64 = parts
    signing_key = _derive_flow_signing_key(provider_config)
    expected_sig = _b64url_encode(
        hmac.new(
            signing_key,
            f"v1.{payload_b64}".encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise OidcFlowError("Invalid OIDC flow cookie signature", reason="invalid_flow_signature")

    try:
        payload_raw = _b64url_decode(payload_b64)
        payload = json.loads(payload_raw.decode("utf-8"))
    except (OidcVerificationError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OidcFlowError("Malformed OIDC flow cookie payload", reason="invalid_flow_cookie") from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise OidcFlowError("Malformed OIDC flow cookie payload", reason="invalid_flow_cookie")

    required_str_fields = ("tenant_id", "provider", "redirect_uri", "pkce_verifier", "state", "nonce")
    for field in required_str_fields:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            raise OidcFlowError("Malformed OIDC flow cookie payload", reason="invalid_flow_cookie")

    exp = payload.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        raise OidcFlowError("Malformed OIDC flow cookie payload", reason="invalid_flow_cookie")

    current_ts = time.time() if now is None else float(now)
    if exp <= current_ts:
        raise OidcFlowError("OIDC login session has expired; please try again", reason="flow_expired")

    if not hmac.compare_digest(payload["provider"], provider_config.provider):
        raise OidcFlowError("OIDC provider mismatch", reason="provider_mismatch")

    if expected_tenant_id is not None and not hmac.compare_digest(
        payload["tenant_id"],
        expected_tenant_id,
    ):
        raise OidcFlowError("OIDC flow cookie does not match this workspace", reason="tenant_mismatch")

    if not expected_state or not hmac.compare_digest(payload["state"], expected_state):
        raise OidcFlowError("Invalid OIDC state parameter", reason="state_mismatch")

    return OidcFlowState(
        tenant_id=payload["tenant_id"],
        provider=payload["provider"],
        redirect_uri=payload["redirect_uri"],
        pkce_verifier=payload["pkce_verifier"],
        state=payload["state"],
        nonce=payload["nonce"],
        exp=exp,
    )


def set_oidc_flow_cookie(response: Response, signed_value: str) -> None:
    """Set the short-lived HttpOnly Secure SameSite=Lax OIDC flow cookie (host-only)."""
    response.set_cookie(
        key=OIDC_FLOW_COOKIE_NAME,
        value=signed_value,
        max_age=OIDC_FLOW_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def clear_oidc_flow_cookie(response: Response) -> None:
    """Clear the host-only OIDC flow cookie."""
    response.delete_cookie(
        key=OIDC_FLOW_COOKIE_NAME,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


async def _bounded_http_json(
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    max_bytes: int = OIDC_HTTP_MAX_BYTES,
    timeout_seconds: float = OIDC_HTTP_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    """Perform a bounded, non-redirecting HTTPS request with strict size and wall-clock caps."""
    effective_transport = transport if transport is not None else _http_transport
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout_seconds),
        "follow_redirects": False,
    }
    if effective_transport is not None:
        client_kwargs["transport"] = effective_transport

    deadline = time.monotonic() + timeout_seconds
    chunks: list[bytes] = []
    total_bytes = 0

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream(method, url, data=data, headers=headers) as response:
                if 300 <= response.status_code < 400:
                    raise OidcVerificationError(
                        "OIDC provider returned an unexpected redirect",
                        reason="unexpected_redirect",
                    )
                content_encoding = (response.headers.get("content-encoding") or "").strip().lower()
                if content_encoding and content_encoding != "identity":
                    raise OidcVerificationError(
                        "OIDC provider returned an unsupported compressed response",
                        reason="unsupported_encoding",
                    )
                if hasattr(response, "_content"):
                    preloaded = response._content
                    if len(preloaded) > max_bytes:
                        raise OidcVerificationError(
                            "OIDC provider response exceeded maximum allowed size",
                            reason="response_too_large",
                        )
                    chunks.append(preloaded)
                else:
                    async for chunk in response.aiter_raw():
                        if time.monotonic() > deadline:
                            raise OidcVerificationError(
                                "OIDC provider request timed out",
                                status_code=504,
                                reason="timeout",
                            )
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise OidcVerificationError(
                                "OIDC provider response exceeded maximum allowed size",
                                reason="response_too_large",
                            )
                        chunks.append(chunk)
                status_code = response.status_code
    except OidcError:
        raise
    except httpx.TimeoutException as exc:
        raise OidcVerificationError(
            "OIDC provider request timed out",
            status_code=504,
            reason="timeout",
        ) from exc
    except httpx.HTTPError as exc:
        logger.error("oidc_http_error error=%s", type(exc).__name__)
        raise OidcVerificationError(
            "Failed to communicate with OIDC provider",
            status_code=502,
            reason="provider_unreachable",
        ) from exc

    raw_body = b"".join(chunks)
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OidcVerificationError(
            "OIDC provider returned invalid JSON",
            reason="invalid_provider_response",
        ) from exc

    if not isinstance(parsed, dict):
        raise OidcVerificationError(
            "OIDC provider returned a non-object JSON payload",
            reason="invalid_provider_response",
        )

    return status_code, parsed


async def exchange_code_for_tokens(
    *,
    provider_config: OidcProviderConfig,
    code: str,
    redirect_uri: str,
    pkce_verifier: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange an authorization code and PKCE verifier at the provider token endpoint."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": provider_config.client_id,
        "client_secret": provider_config.client_secret,
        "code_verifier": pkce_verifier,
    }
    status_code, body = await _bounded_http_json(
        "POST",
        provider_config.token_endpoint,
        data=form,
        transport=transport,
    )
    if status_code < 200 or status_code >= 300:
        logger.warning(
            "oidc_token_exchange_rejected provider=%s status=%s",
            provider_config.provider,
            status_code,
        )
        raise OidcVerificationError(
            "OIDC token exchange failed",
            status_code=401,
            reason="token_exchange_failed",
        )
    id_token = body.get("id_token")
    if not isinstance(id_token, str) or not id_token.strip():
        raise OidcVerificationError(
            "OIDC provider response did not include an id_token",
            status_code=401,
            reason="missing_id_token",
        )
    return body


async def fetch_jwks(
    jwks_uri: str,
    *,
    force_refresh: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Fetch and cache the provider's JWK Set with bounded response limits."""
    now_mono = time.monotonic()
    if not force_refresh:
        cached = _jwks_cache.get(jwks_uri)
        if cached is not None and cached[0] > now_mono:
            return cached[1]

    status_code, body = await _bounded_http_json(
        "GET",
        jwks_uri,
        transport=transport,
    )
    if status_code != 200:
        raise OidcVerificationError(
            "Failed to fetch OIDC signing keys",
            status_code=502,
            reason="jwks_fetch_failed",
        )

    keys = body.get("keys")
    if not isinstance(keys, list) or not keys:
        raise OidcVerificationError(
            "OIDC provider returned an invalid JWK Set",
            status_code=502,
            reason="invalid_jwks",
        )

    valid_keys = [k for k in keys if isinstance(k, dict)]
    if not valid_keys:
        raise OidcVerificationError(
            "OIDC provider returned no usable keys",
            status_code=502,
            reason="invalid_jwks",
        )

    _jwks_cache[jwks_uri] = (now_mono + OIDC_JWKS_CACHE_TTL_SECONDS, valid_keys)
    return valid_keys


def _rsa_public_key_from_jwk(jwk: dict[str, Any]) -> RSAPublicKey:
    """Construct a cryptography RSAPublicKey from an RSA JWK dictionary."""
    if jwk.get("kty") != "RSA":
        raise OidcVerificationError("Selected JWK is not an RSA key", reason="invalid_jwk")
    use = jwk.get("use")
    if use is not None and use != "sig":
        raise OidcVerificationError("Selected JWK is not a signing key", reason="invalid_jwk")
    jwk_alg = jwk.get("alg")
    if jwk_alg is not None and jwk_alg not in OIDC_ALLOWED_JWT_ALGS:
        raise OidcVerificationError("Selected JWK uses an unsupported algorithm", reason="invalid_jwk")

    n_b64 = jwk.get("n")
    e_b64 = jwk.get("e")
    if not isinstance(n_b64, str) or not isinstance(e_b64, str):
        raise OidcVerificationError("RSA JWK is missing modulus or exponent", reason="invalid_jwk")

    n_int = int.from_bytes(_b64url_decode(n_b64), "big")
    e_int = int.from_bytes(_b64url_decode(e_b64), "big")
    if n_int <= 0 or e_int <= 1 or n_int.bit_length() < _MIN_RSA_MODULUS_BITS:
        raise OidcVerificationError("RSA JWK parameters are invalid or too weak", reason="invalid_jwk")

    try:
        return RSAPublicNumbers(e_int, n_int).public_key()
    except ValueError as exc:
        raise OidcVerificationError("Invalid RSA public key parameters", reason="invalid_jwk") from exc


def _select_jwk_by_kid(keys: list[dict[str, Any]], kid: str) -> dict[str, Any] | None:
    for key in keys:
        if key.get("kid") == kid and key.get("kty") == "RSA":
            use = key.get("use")
            if use is None or use == "sig":
                return key
    return None


def _validate_issuer(claims: dict[str, Any], provider_config: OidcProviderConfig) -> str:
    iss = claims.get("iss")
    if not isinstance(iss, str) or not iss:
        raise OidcVerificationError("ID token is missing issuer claim", reason="invalid_issuer")

    if provider_config.provider == "google":
        if not hmac.compare_digest(iss, "https://accounts.google.com"):
            raise OidcVerificationError("Invalid Google ID token issuer", reason="invalid_issuer")
        return iss

    # Microsoft Entra ID v2.0 issuer validation
    ms_tenant = provider_config.microsoft_tenant
    if ms_tenant in ("common", "organizations", "consumers"):
        tid = claims.get("tid")
        if not isinstance(tid, str) or not _UUID_PATTERN.fullmatch(tid):
            raise OidcVerificationError(
                "Microsoft ID token is missing a valid tenant ID claim",
                reason="invalid_issuer",
            )
        if ms_tenant == "consumers" and tid.lower() != _MS_CONSUMERS_TID:
            raise OidcVerificationError("Invalid Microsoft consumer tenant", reason="invalid_issuer")
        if ms_tenant == "organizations" and tid.lower() == _MS_CONSUMERS_TID:
            raise OidcVerificationError("Personal Microsoft accounts are not allowed", reason="invalid_issuer")
        expected_iss = f"https://login.microsoftonline.com/{tid}/v2.0"
        if not hmac.compare_digest(iss, expected_iss):
            raise OidcVerificationError("Invalid Microsoft ID token issuer", reason="invalid_issuer")
        return iss

    expected_iss = f"https://login.microsoftonline.com/{ms_tenant}/v2.0"
    if _UUID_PATTERN.fullmatch(ms_tenant):
        tid = claims.get("tid")
        if tid is not None and (not isinstance(tid, str) or tid.lower() != ms_tenant.lower()):
            raise OidcVerificationError("Microsoft ID token tenant mismatch", reason="invalid_issuer")
        if not hmac.compare_digest(iss.lower(), expected_iss.lower()):
            raise OidcVerificationError("Invalid Microsoft ID token issuer", reason="invalid_issuer")
    else:
        if not hmac.compare_digest(iss, expected_iss):
            raise OidcVerificationError("Invalid Microsoft ID token issuer", reason="invalid_issuer")
    return iss


def _validate_audience(claims: dict[str, Any], client_id: str) -> None:
    aud = claims.get("aud")
    azp = claims.get("azp")

    if isinstance(aud, str):
        if not hmac.compare_digest(aud, client_id):
            raise OidcVerificationError("ID token audience mismatch", reason="invalid_audience")
        if azp is not None:
            if not isinstance(azp, str) or not hmac.compare_digest(azp, client_id):
                raise OidcVerificationError("ID token authorized party mismatch", reason="invalid_azp")
        return

    if isinstance(aud, list) and aud and all(isinstance(item, str) for item in aud):
        if not any(hmac.compare_digest(item, client_id) for item in aud):
            raise OidcVerificationError("ID token audience mismatch", reason="invalid_audience")
        if len(aud) > 1:
            if not isinstance(azp, str) or not hmac.compare_digest(azp, client_id):
                raise OidcVerificationError(
                    "ID token with multiple audiences must include matching azp",
                    reason="invalid_azp",
                )
        elif azp is not None and (not isinstance(azp, str) or not hmac.compare_digest(azp, client_id)):
            raise OidcVerificationError("ID token authorized party mismatch", reason="invalid_azp")
        return

    raise OidcVerificationError("ID token is missing valid audience claim", reason="invalid_audience")


def _is_numeric_timestamp(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_timestamps(claims: dict[str, Any], *, now: float) -> None:
    exp = claims.get("exp")
    if not _is_numeric_timestamp(exp):
        raise OidcVerificationError("ID token is missing exp claim", reason="invalid_exp")
    if float(exp) + OIDC_CLOCK_SKEW_SECONDS < now:
        raise OidcVerificationError("ID token has expired", reason="token_expired")

    iat = claims.get("iat")
    if not _is_numeric_timestamp(iat):
        raise OidcVerificationError("ID token is missing iat claim", reason="invalid_iat")
    if float(iat) - OIDC_CLOCK_SKEW_SECONDS > now:
        raise OidcVerificationError("ID token issued-at time is in the future", reason="invalid_iat")

    nbf = claims.get("nbf")
    if nbf is not None:
        if not _is_numeric_timestamp(nbf):
            raise OidcVerificationError("ID token has invalid nbf claim", reason="invalid_nbf")
        if float(nbf) - OIDC_CLOCK_SKEW_SECONDS > now:
            raise OidcVerificationError("ID token is not yet valid", reason="invalid_nbf")


def _extract_verified_email(claims: dict[str, Any], provider: str) -> str:
    raw_email = claims.get("email")
    if not isinstance(raw_email, str) or not raw_email.strip():
        raise OidcVerificationError("ID token is missing email claim", reason="missing_email")

    normalized_email = raw_email.strip().lower()
    if len(normalized_email) > 254 or not _EMAIL_PATTERN.fullmatch(normalized_email):
        raise OidcVerificationError("ID token contains an invalid email address", reason="invalid_email")

    email_verified = claims.get("email_verified")
    if provider == "google":
        if email_verified is not True:
            raise OidcVerificationError(
                "Google account email is not verified",
                reason="email_unverified",
            )
        return normalized_email

    # Microsoft: explicitly reject false/non-bool email_verified, and require either
    # email_verified is True or xms_edov is truthy (1/True) when email_verified is omitted.
    if "email_verified" in claims:
        if email_verified is not True:
            raise OidcVerificationError(
                "Microsoft account email is not verified",
                reason="email_unverified",
            )
        return normalized_email

    xms_edov = claims.get("xms_edov")
    if xms_edov is True or (isinstance(xms_edov, int) and not isinstance(xms_edov, bool) and xms_edov == 1):
        return normalized_email

    raise OidcVerificationError(
        "Microsoft account email is not verified",
        reason="email_unverified",
    )


async def verify_id_token(
    id_token: str,
    *,
    provider_config: OidcProviderConfig,
    expected_nonce: str,
    transport: httpx.AsyncBaseTransport | None = None,
    now: float | None = None,
) -> VerifiedOidcIdentity:
    """Strictly parse and cryptographically verify an RS256 OIDC ID token."""
    if not isinstance(id_token, str) or not id_token.strip():
        raise OidcVerificationError("Missing ID token", reason="missing_id_token")

    parts = id_token.strip().split(".")
    if len(parts) != 3:
        raise OidcVerificationError("Malformed JWT structure", reason="malformed_jwt")

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except (OidcVerificationError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OidcVerificationError("Malformed JWT encoding", reason="malformed_jwt") from exc

    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OidcVerificationError("Malformed JWT JSON objects", reason="malformed_jwt")

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in OIDC_ALLOWED_JWT_ALGS:
        raise OidcVerificationError(
            "Unsupported or disallowed JWT signing algorithm",
            reason="disallowed_alg",
        )

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid.strip():
        raise OidcVerificationError("JWT header is missing kid", reason="missing_kid")

    keys = await fetch_jwks(provider_config.jwks_uri, force_refresh=False, transport=transport)
    jwk = _select_jwk_by_kid(keys, kid)
    if jwk is None:
        # Key rotation fallback: refresh JWKS once on unknown kid.
        keys = await fetch_jwks(provider_config.jwks_uri, force_refresh=True, transport=transport)
        jwk = _select_jwk_by_kid(keys, kid)
    if jwk is None:
        raise OidcVerificationError("Unable to find matching JWK for kid", reason="unknown_kid")

    public_key = _rsa_public_key_from_jwk(jwk)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        public_key.verify(
            signature,
            signing_input,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise OidcVerificationError("Invalid ID token signature", reason="invalid_signature") from exc

    current_ts = time.time() if now is None else float(now)
    issuer = _validate_issuer(claims, provider_config)
    _validate_audience(claims, provider_config.client_id)
    _validate_timestamps(claims, now=current_ts)

    token_nonce = claims.get("nonce")
    if (
        not isinstance(token_nonce, str)
        or not expected_nonce
        or not hmac.compare_digest(token_nonce, expected_nonce)
    ):
        raise OidcVerificationError("ID token nonce mismatch", reason="nonce_mismatch")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
        raise OidcVerificationError("ID token is missing valid subject claim", reason="invalid_subject")

    verified_email = _extract_verified_email(claims, provider_config.provider)

    return VerifiedOidcIdentity(
        provider=provider_config.provider,
        subject=subject.strip(),
        email=verified_email,
        email_verified=True,
        issuer=issuer,
    )
