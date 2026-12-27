"""Encrypted per-tenant secret storage and non-secret provider configuration."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import re
import sqlite3
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import settings
from db.control import control_db_exists, get_control_session
from security.logging import redact_text
from tenants.errors import TenantError, TenantNotFoundError
from tenants.slugs import validate_tenant_id

SUPPORTED_SECRET_PROVIDERS: frozenset[str] = frozenset(
    {"llm", "intercom", "sentry", "github", "intercom_webhook", "slack"}
)
SUPPORTED_LLM_PROVIDERS: frozenset[str] = frozenset(
    {"anthropic", "openrouter", "openai_compatible"}
)
SUPPORTED_PLAN_TIERS: frozenset[str] = frozenset({"free", "pilot", "pro"})

_BOOL_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "outbound_intercom_enabled",
        "outbound_slack_enabled",
    }
)
_POSITIVE_INT_QUOTA_KEYS: frozenset[str] = frozenset(
    {
        "daily_webhook_limit",
        "monthly_ticket_limit",
        "max_sse_connections",
    }
)
ALLOWED_QUOTA_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "plan_tier",
        "daily_webhook_limit",
        "monthly_ticket_limit",
        "max_sse_connections",
    }
)
# Tenant self-service non-secret settings (operator quota entitlements are strictly excluded).
ALLOWED_TENANT_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "llm_provider",
        "llm_model",
        "llm_base_url",
        "sentry_org",
        "github_repo",
        "intercom_workspace_id",
        "outbound_intercom_enabled",
        "outbound_slack_enabled",
        "intercom_admin_id",
        "slack_channel",
    }
)
ALLOWED_SETTINGS_KEYS: frozenset[str] = ALLOWED_TENANT_SETTINGS_KEYS

_MAX_QUOTA_LIMIT = 10_000_000

CIPHERTEXT_VERSION = "v1"
CIPHERTEXT_PREFIX = f"{CIPHERTEXT_VERSION}:"
_AES_KEY_BYTES = 32
_GCM_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16

_HEX_KEY_PATTERN = re.compile(r"\A[0-9a-fA-F]{64}\Z")
_URLSAFE_B64_PATTERN = re.compile(r"\A[A-Za-z0-9_-]+={0,2}\Z")
_SENTRY_ORG_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_GITHUB_REPO_PATTERN = re.compile(
    r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}\Z"
)
_INTERCOM_WORKSPACE_PATTERN = re.compile(r"\A[A-Za-z0-9._-]{1,100}\Z")
_INTERCOM_ADMIN_ID_PATTERN = re.compile(r"\A[A-Za-z0-9._-]{1,100}\Z")
_SLACK_CHANNEL_PATTERN = re.compile(r"\A#?[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_LLM_MODEL_PATTERN = re.compile(r"\A[^\x00-\x1f\x7f]{1,200}\Z")

_SECRET_SETTING_MARKERS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "private_key",
    "credential",
    "authorization",
    "auth",
    "cookie",
    "bearer",
    "key",
)


class SecretError(TenantError):
    """Base exception for tenant secret management failures."""


class SecretMasterKeyError(SecretError):
    """Raised when the master encryption key is missing, invalid, or misconfigured."""


class SecretDecryptionError(SecretError):
    """Raised when ciphertext cannot be authenticated or decrypted."""


class InvalidSecretProviderError(SecretError, ValueError):
    """Raised when an unsupported secret provider name is requested."""


class InvalidTenantSettingsError(SecretError, ValueError):
    """Raised when non-secret tenant settings are invalid or contain secret fields."""


@dataclass(frozen=True)
class TenantSecretMetadata:
    """Non-secret metadata describing a stored tenant secret."""

    tenant_id: str
    provider: str
    key_version: int
    configured: bool = True
    created_at: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "provider": self.provider,
            "key_version": self.key_version,
            "configured": self.configured,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def validate_secret_provider(provider: str) -> str:
    """Validate and normalize a tenant secret provider identifier."""
    if not isinstance(provider, str):
        raise InvalidSecretProviderError("Secret provider must be a string")
    normalized = provider.strip().lower()
    if normalized not in SUPPORTED_SECRET_PROVIDERS:
        raise InvalidSecretProviderError(
            f"Unsupported secret provider: {provider!r}"
        )
    return normalized


def _parse_master_key_text(text: str) -> bytes:
    """Parse 64-char hex, standard base64, or urlsafe-base64 32-byte key material."""
    cleaned = text.strip()
    if not cleaned:
        raise SecretMasterKeyError("Master key is empty")

    if _HEX_KEY_PATTERN.fullmatch(cleaned):
        decoded = bytes.fromhex(cleaned)
        if len(decoded) == _AES_KEY_BYTES:
            return decoded

    try:
        decoded = base64.b64decode(cleaned, validate=True)
        if len(decoded) == _AES_KEY_BYTES:
            return decoded
    except (binascii.Error, ValueError):
        pass

    if _URLSAFE_B64_PATTERN.fullmatch(cleaned):
        padded = cleaned + ("=" * (-len(cleaned) % 4))
        try:
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            if len(decoded) == _AES_KEY_BYTES:
                return decoded
        except (binascii.Error, ValueError):
            pass

    raise SecretMasterKeyError(
        "Master key must be 32 bytes (64-char hex or base64-encoded 32 bytes)"
    )


def _parse_master_key_bytes(raw: bytes) -> bytes:
    """Parse raw 32-byte binary, 64-char hex, or base64-encoded 32-byte key material."""
    if not raw:
        raise SecretMasterKeyError("Master key file is empty")

    if len(raw) == _AES_KEY_BYTES:
        return raw

    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise SecretMasterKeyError(
            "Master key file does not contain a valid 32-byte key"
        ) from exc

    if not text:
        raise SecretMasterKeyError("Master key file is empty")

    return _parse_master_key_text(text)


def _load_master_key_from_file(path: Path) -> bytes:
    """Load and validate the 256-bit master encryption key from a file on disk."""
    try:
        st = path.stat()
    except OSError as exc:
        raise SecretMasterKeyError(
            "Master key file is missing or unreadable"
        ) from exc

    if not stat.S_ISREG(st.st_mode):
        raise SecretMasterKeyError("Master key path must be a regular file")

    if settings.PRODUCTION_MODE or settings.ENFORCE_KEY_FILE_PERMISSIONS:
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o077) != 0:
            raise SecretMasterKeyError(
                "Master key file permissions are too permissive; mode 0600 is required"
            )

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise SecretMasterKeyError(
            "Master key file is missing or unreadable"
        ) from exc

    return _parse_master_key_bytes(raw_bytes)


def load_master_key(key_file: str | Path | None = None) -> bytes:
    """Load and validate the 256-bit master encryption key from disk or environment.

    Precedence:
    1. Explicit ``key_file`` argument (always loaded from that file).
    2. Configured ``settings.NEXUS_MASTER_KEY_FILE`` when the file exists on disk.
    3. Configured ``settings.NEXUS_MASTER_KEY`` environment variable (64-char hex or
       base64/urlsafe-base64 decoding to 32 bytes).

    Fails closed when the key is missing, unreadable, empty, malformed, or has
    group/other permission bits set while permission enforcement is active.
    Never includes key material in exception messages.
    """
    if key_file is not None:
        if not str(key_file).strip():
            raise SecretMasterKeyError("Master key file path is not configured")
        return _load_master_key_from_file(Path(key_file))

    raw_path = settings.NEXUS_MASTER_KEY_FILE
    env_key = (settings.NEXUS_MASTER_KEY or "").strip()

    if raw_path is not None and str(raw_path).strip():
        path = Path(raw_path)
        try:
            path.stat()
        except FileNotFoundError:
            if env_key:
                return _parse_master_key_text(env_key)
            raise SecretMasterKeyError(
                "Master key file is missing or unreadable"
            ) from None
        except OSError as exc:
            raise SecretMasterKeyError(
                "Master key file is missing or unreadable"
            ) from exc
        return _load_master_key_from_file(path)

    if env_key:
        return _parse_master_key_text(env_key)

    raise SecretMasterKeyError("Master key is not configured")


def _build_aad(tenant_id: str, provider: str, key_version: int) -> bytes:
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_provider = validate_secret_provider(provider)
    if not isinstance(key_version, int) or isinstance(key_version, bool) or key_version < 1:
        raise ValueError("key_version must be a positive integer")
    return f"{CIPHERTEXT_VERSION}:{validated_tenant_id}:{validated_provider}:{key_version}".encode(
        "utf-8"
    )


def encrypt_secret(
    plaintext: str,
    *,
    tenant_id: str,
    provider: str,
    key_version: int = 1,
    master_key: bytes | None = None,
) -> str:
    """Encrypt a tenant secret using AES-256-GCM with tenant/provider/version AAD."""
    if not isinstance(plaintext, str) or not plaintext.strip():
        raise ValueError("Secret value must not be empty")

    aad = _build_aad(tenant_id, provider, key_version)
    key = master_key if master_key is not None else load_master_key()
    if not isinstance(key, (bytes, bytearray)) or len(key) != _AES_KEY_BYTES:
        raise SecretMasterKeyError("Master key must be exactly 32 bytes")

    nonce = os.urandom(_GCM_NONCE_BYTES)
    ciphertext_bytes = AESGCM(bytes(key)).encrypt(
        nonce,
        plaintext.encode("utf-8"),
        aad,
    )
    encoded = base64.urlsafe_b64encode(nonce + ciphertext_bytes).decode("ascii")
    return f"{CIPHERTEXT_PREFIX}{encoded}"


def decrypt_secret(
    ciphertext: str,
    *,
    tenant_id: str,
    provider: str,
    key_version: int = 1,
    master_key: bytes | None = None,
) -> str:
    """Authenticate and decrypt a tenant secret, failing closed on any tamper or key mismatch."""
    aad = _build_aad(tenant_id, provider, key_version)

    if not isinstance(ciphertext, str) or not ciphertext.startswith(CIPHERTEXT_PREFIX):
        raise SecretDecryptionError("Unsupported or malformed tenant secret ciphertext")

    encoded = ciphertext[len(CIPHERTEXT_PREFIX) :]
    if not encoded or not _URLSAFE_B64_PATTERN.fullmatch(encoded):
        raise SecretDecryptionError("Malformed tenant secret ciphertext")

    try:
        padded = encoded + ("=" * (-len(encoded) % 4))
        blob = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise SecretDecryptionError("Malformed tenant secret ciphertext") from exc

    if len(blob) < _GCM_NONCE_BYTES + _GCM_TAG_BYTES:
        raise SecretDecryptionError("Malformed tenant secret ciphertext")

    key = master_key if master_key is not None else load_master_key()
    if not isinstance(key, (bytes, bytearray)) or len(key) != _AES_KEY_BYTES:
        raise SecretMasterKeyError("Master key must be exactly 32 bytes")

    nonce = blob[:_GCM_NONCE_BYTES]
    encrypted_body = blob[_GCM_NONCE_BYTES:]

    try:
        plaintext_bytes = AESGCM(bytes(key)).decrypt(nonce, encrypted_body, aad)
    except (InvalidTag, ValueError) as exc:
        raise SecretDecryptionError(
            "Failed to decrypt tenant secret; master key mismatch or ciphertext integrity error"
        ) from exc

    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretDecryptionError(
            "Failed to decode decrypted tenant secret"
        ) from exc


def _save_secret_with_conn(
    conn: sqlite3.Connection,
    tenant_id: str,
    provider: str,
    plaintext: str,
    master_key: bytes,
) -> TenantSecretMetadata:
    tenant_row = conn.execute(
        "SELECT status FROM tenants WHERE id = ?",
        (tenant_id,),
    ).fetchone()
    if tenant_row is None or tenant_row["status"] == "deleted":
        raise TenantNotFoundError(f"Unknown tenant: {tenant_id}")

    existing = conn.execute(
        """SELECT id, key_version, created_at
           FROM tenant_secrets
           WHERE tenant_id = ? AND provider = ?""",
        (tenant_id, provider),
    ).fetchone()

    now = _utc_now()
    if existing is not None:
        next_version = int(existing["key_version"]) + 1
        ciphertext = encrypt_secret(
            plaintext,
            tenant_id=tenant_id,
            provider=provider,
            key_version=next_version,
            master_key=master_key,
        )
        conn.execute(
            """UPDATE tenant_secrets
               SET ciphertext = ?, key_version = ?, updated_at = ?
               WHERE tenant_id = ? AND provider = ?""",
            (ciphertext, next_version, now, tenant_id, provider),
        )
        created_at = existing["created_at"]
    else:
        next_version = 1
        secret_id = f"sec_{uuid.uuid4().hex[:16]}"
        ciphertext = encrypt_secret(
            plaintext,
            tenant_id=tenant_id,
            provider=provider,
            key_version=next_version,
            master_key=master_key,
        )
        conn.execute(
            """INSERT INTO tenant_secrets
               (id, tenant_id, provider, ciphertext, key_version, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (secret_id, tenant_id, provider, ciphertext, next_version, now, now),
        )
        created_at = now

    return TenantSecretMetadata(
        tenant_id=tenant_id,
        provider=provider,
        key_version=next_version,
        configured=True,
        created_at=created_at,
        updated_at=now,
    )


def save_tenant_secret(
    tenant_id: str,
    provider: str,
    plaintext: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> TenantSecretMetadata:
    """Atomically store or rotate an encrypted tenant secret and return non-secret metadata."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_provider = validate_secret_provider(provider)
    if not isinstance(plaintext, str) or not plaintext.strip():
        raise ValueError("Secret value must not be empty")

    # Fail closed before taking a database write lock if the master key is unavailable.
    master_key = load_master_key()

    if conn is not None:
        return _save_secret_with_conn(
            conn,
            validated_tenant_id,
            validated_provider,
            plaintext,
            master_key,
        )

    with get_control_session(immediate=True) as owned_conn:
        return _save_secret_with_conn(
            owned_conn,
            validated_tenant_id,
            validated_provider,
            plaintext,
            master_key,
        )


def get_tenant_secret(
    tenant_id: str,
    provider: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> str | None:
    """Load and decrypt a tenant secret fresh from the control database."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_provider = validate_secret_provider(provider)

    sql = """SELECT ciphertext, key_version
             FROM tenant_secrets
             WHERE tenant_id = ? AND provider = ?"""

    if conn is not None:
        row = conn.execute(sql, (validated_tenant_id, validated_provider)).fetchone()
    else:
        if not control_db_exists():
            return None
        with get_control_session() as owned_conn:
            row = owned_conn.execute(
                sql, (validated_tenant_id, validated_provider)
            ).fetchone()

    if row is None:
        return None

    return decrypt_secret(
        row["ciphertext"],
        tenant_id=validated_tenant_id,
        provider=validated_provider,
        key_version=int(row["key_version"]),
    )


def list_tenant_secrets(
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[TenantSecretMetadata]:
    """Return non-secret metadata for all configured secrets of a tenant."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    sql = """SELECT tenant_id, provider, key_version, created_at, updated_at
             FROM tenant_secrets
             WHERE tenant_id = ?
             ORDER BY provider ASC"""

    if conn is not None:
        rows = conn.execute(sql, (validated_tenant_id,)).fetchall()
    else:
        if not control_db_exists():
            return []
        with get_control_session() as owned_conn:
            rows = owned_conn.execute(sql, (validated_tenant_id,)).fetchall()

    return [
        TenantSecretMetadata(
            tenant_id=row["tenant_id"],
            provider=row["provider"],
            key_version=int(row["key_version"]),
            configured=True,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in rows
    ]


def delete_tenant_secret(
    tenant_id: str,
    provider: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Delete a tenant's stored secret for the specified provider."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_provider = validate_secret_provider(provider)
    sql = "DELETE FROM tenant_secrets WHERE tenant_id = ? AND provider = ?"

    if conn is not None:
        cursor = conn.execute(sql, (validated_tenant_id, validated_provider))
        return cursor.rowcount > 0

    if not control_db_exists():
        return False
    with get_control_session(immediate=True) as owned_conn:
        cursor = owned_conn.execute(sql, (validated_tenant_id, validated_provider))
        return cursor.rowcount > 0


def validate_llm_base_url(url: str) -> str:
    """Validate an OpenAI-compatible base URL against unsafe schemes and SSRF targets."""
    if not isinstance(url, str) or not url.strip():
        raise InvalidTenantSettingsError("llm_base_url must be a non-empty URL")

    cleaned = url.strip()
    if len(cleaned) > 512:
        raise InvalidTenantSettingsError("llm_base_url exceeds maximum length")

    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise InvalidTenantSettingsError("llm_base_url is not a valid URL") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise InvalidTenantSettingsError("llm_base_url must use https://")

    if parsed.username or parsed.password:
        raise InvalidTenantSettingsError(
            "llm_base_url must not contain embedded credentials"
        )
    if parsed.query or parsed.fragment:
        raise InvalidTenantSettingsError(
            "llm_base_url must not include query strings or fragments"
        )

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise InvalidTenantSettingsError("llm_base_url must include a valid host")

    is_local_host = hostname in ("localhost", "127.0.0.1", "::1")

    if scheme == "http":
        if settings.PRODUCTION_MODE or not is_local_host:
            raise InvalidTenantSettingsError(
                "llm_base_url must use https:// (http:// is allowed only for localhost outside production)"
            )

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise InvalidTenantSettingsError(
                "llm_base_url host IP address is not allowed"
            )
        if settings.PRODUCTION_MODE and (ip.is_private or ip.is_loopback):
            raise InvalidTenantSettingsError(
                "llm_base_url must not target private or loopback IP addresses in production"
            )
        if not settings.PRODUCTION_MODE and ip.is_private and not ip.is_loopback:
            raise InvalidTenantSettingsError(
                "llm_base_url must not target private network IP addresses"
            )
    elif settings.PRODUCTION_MODE and is_local_host:
        raise InvalidTenantSettingsError(
            "llm_base_url must not target localhost in production"
        )

    try:
        _ = parsed.port
    except ValueError as exc:
        raise InvalidTenantSettingsError("llm_base_url contains an invalid port") from exc

    return cleaned.rstrip("/")


def validate_sentry_org(org: str) -> str:
    """Validate a Sentry organization slug."""
    if not isinstance(org, str):
        raise InvalidTenantSettingsError("sentry_org must be a string")
    cleaned = org.strip()
    if not cleaned or ".." in cleaned or not _SENTRY_ORG_PATTERN.fullmatch(cleaned):
        raise InvalidTenantSettingsError(
            "sentry_org must contain only letters, digits, dots, underscores, or hyphens"
        )
    return cleaned


def validate_github_repo(repo: str) -> str:
    """Validate a GitHub repository identifier in owner/repo format."""
    if not isinstance(repo, str):
        raise InvalidTenantSettingsError("github_repo must be a string")
    cleaned = repo.strip()
    if not cleaned or ".." in cleaned or not _GITHUB_REPO_PATTERN.fullmatch(cleaned):
        raise InvalidTenantSettingsError(
            "github_repo must be in valid 'owner/repo' format"
        )
    return cleaned


def _looks_like_secret_key(key: str) -> bool:
    lowered = key.strip().lower()
    if lowered in ALLOWED_TENANT_SETTINGS_KEYS:
        return False
    return any(marker in lowered for marker in _SECRET_SETTING_MARKERS)


def validate_provider_settings_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate a patch of non-secret tenant provider settings."""
    if not isinstance(patch, dict):
        raise InvalidTenantSettingsError("Tenant settings payload must be an object")

    validated: dict[str, Any] = {}
    for raw_key, raw_value in patch.items():
        if not isinstance(raw_key, str):
            raise InvalidTenantSettingsError("Tenant setting keys must be strings")
        key = raw_key.strip()
        if _looks_like_secret_key(key):
            raise InvalidTenantSettingsError(
                f"Secret field '{key}' is not allowed in non-secret tenant settings"
            )
        if key not in ALLOWED_TENANT_SETTINGS_KEYS:
            raise InvalidTenantSettingsError(f"Unsupported tenant setting: '{key}'")

        if raw_value is None:
            validated[key] = None
            continue

        if key in _BOOL_SETTINGS_KEYS:
            if not isinstance(raw_value, bool):
                raise InvalidTenantSettingsError(
                    f"Tenant setting '{key}' must be a boolean"
                )
            validated[key] = raw_value
            continue

        if not isinstance(raw_value, str):
            raise InvalidTenantSettingsError(f"Tenant setting '{key}' must be a string")

        cleaned = raw_value.strip()
        if not cleaned:
            validated[key] = None
            continue

        if key == "llm_provider":
            normalized_provider = cleaned.lower()
            if normalized_provider not in SUPPORTED_LLM_PROVIDERS:
                raise InvalidTenantSettingsError(
                    "llm_provider must be one of: anthropic, openrouter, openai_compatible"
                )
            validated[key] = normalized_provider
        elif key == "llm_model":
            if not _LLM_MODEL_PATTERN.fullmatch(cleaned):
                raise InvalidTenantSettingsError("llm_model contains invalid characters or exceeds 200 chars")
            validated[key] = cleaned
        elif key == "llm_base_url":
            validated[key] = validate_llm_base_url(cleaned)
        elif key == "sentry_org":
            validated[key] = validate_sentry_org(cleaned)
        elif key == "github_repo":
            validated[key] = validate_github_repo(cleaned)
        elif key == "intercom_workspace_id":
            if not _INTERCOM_WORKSPACE_PATTERN.fullmatch(cleaned):
                raise InvalidTenantSettingsError(
                    "intercom_workspace_id contains invalid characters"
                )
            validated[key] = cleaned
        elif key == "intercom_admin_id":
            if not _INTERCOM_ADMIN_ID_PATTERN.fullmatch(cleaned):
                raise InvalidTenantSettingsError(
                    "intercom_admin_id contains invalid characters"
                )
            validated[key] = cleaned
        elif key == "slack_channel":
            if not _SLACK_CHANNEL_PATTERN.fullmatch(cleaned):
                raise InvalidTenantSettingsError(
                    "slack_channel must be a valid Slack channel name or ID"
                )
            validated[key] = cleaned

    return validated


def validate_quota_settings_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate an operator-controlled patch of tenant plan tier and quota limits."""
    if not isinstance(patch, dict):
        raise InvalidTenantSettingsError("Quota settings payload must be an object")

    validated: dict[str, Any] = {}
    for raw_key, raw_value in patch.items():
        if not isinstance(raw_key, str):
            raise InvalidTenantSettingsError("Quota setting keys must be strings")
        key = raw_key.strip()
        if key not in ALLOWED_QUOTA_SETTINGS_KEYS:
            raise InvalidTenantSettingsError(f"Unsupported quota setting: '{key}'")

        if raw_value is None:
            validated[key] = None
            continue

        if key in _POSITIVE_INT_QUOTA_KEYS:
            if (
                not isinstance(raw_value, int)
                or isinstance(raw_value, bool)
                or raw_value <= 0
                or raw_value > _MAX_QUOTA_LIMIT
            ):
                raise InvalidTenantSettingsError(
                    f"Quota setting '{key}' must be a positive integer"
                )
            validated[key] = raw_value
            continue

        if key == "plan_tier":
            if not isinstance(raw_value, str):
                raise InvalidTenantSettingsError("Quota setting 'plan_tier' must be a string")
            cleaned = raw_value.strip().lower()
            if not cleaned:
                validated[key] = None
                continue
            if cleaned not in SUPPORTED_PLAN_TIERS:
                raise InvalidTenantSettingsError(
                    "plan_tier must be one of: free, pilot, pro"
                )
            validated[key] = cleaned

    return validated


def _parse_settings_json(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, Any] = {}
    for key, value in parsed.items():
        if key not in ALLOWED_TENANT_SETTINGS_KEYS:
            continue
        if key in _BOOL_SETTINGS_KEYS:
            if isinstance(value, bool):
                result[key] = value
        elif isinstance(value, str) and value.strip():
            result[key] = value
    return result


def _parse_quota_settings_json(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, Any] = {}
    for key, value in parsed.items():
        if key not in ALLOWED_QUOTA_SETTINGS_KEYS:
            continue
        if key in _POSITIVE_INT_QUOTA_KEYS:
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 < value <= _MAX_QUOTA_LIMIT
            ):
                result[key] = value
        elif key == "plan_tier" and isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in SUPPORTED_PLAN_TIERS:
                result[key] = normalized
    return result


def _parse_raw_settings_dict(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def get_tenant_provider_settings(
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Read validated non-secret provider configuration from tenants.settings_json."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    sql = "SELECT settings_json, status FROM tenants WHERE id = ?"

    if conn is not None:
        row = conn.execute(sql, (validated_tenant_id,)).fetchone()
    else:
        if not control_db_exists():
            raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")
        with get_control_session() as owned_conn:
            row = owned_conn.execute(sql, (validated_tenant_id,)).fetchone()

    if row is None or row["status"] == "deleted":
        raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")

    return _parse_settings_json(row["settings_json"])


def _update_settings_with_conn(
    conn: sqlite3.Connection,
    tenant_id: str,
    validated_patch: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT settings_json, status FROM tenants WHERE id = ?",
        (tenant_id,),
    ).fetchone()
    if row is None or row["status"] == "deleted":
        raise TenantNotFoundError(f"Unknown tenant: {tenant_id}")

    raw_existing = _parse_raw_settings_dict(row["settings_json"])
    current = _parse_settings_json(row["settings_json"])
    for key, value in validated_patch.items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value

    # Preserve internal non-provider keys (such as custom_domain_txt_token) on disk.
    persisted = {
        key: value
        for key, value in raw_existing.items()
        if key not in ALLOWED_TENANT_SETTINGS_KEYS
    }
    persisted.update(current)

    now = _utc_now()
    conn.execute(
        """UPDATE tenants
           SET settings_json = ?, updated_at = ?
           WHERE id = ?""",
        (json.dumps(persisted, sort_keys=True), now, tenant_id),
    )
    return current


def update_tenant_provider_settings(
    tenant_id: str,
    patch: dict[str, Any],
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Atomically validate and merge non-secret provider configuration into tenants.settings_json."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_patch = validate_provider_settings_patch(patch)

    if conn is not None:
        return _update_settings_with_conn(conn, validated_tenant_id, validated_patch)

    with get_control_session(immediate=True) as owned_conn:
        return _update_settings_with_conn(
            owned_conn,
            validated_tenant_id,
            validated_patch,
        )


def get_tenant_quota_settings(
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Read operator-controlled plan tier and quota limits from tenants.settings_json."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    sql = "SELECT settings_json, status FROM tenants WHERE id = ?"

    if conn is not None:
        row = conn.execute(sql, (validated_tenant_id,)).fetchone()
    else:
        if not control_db_exists():
            raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")
        with get_control_session() as owned_conn:
            row = owned_conn.execute(sql, (validated_tenant_id,)).fetchone()

    if row is None or row["status"] == "deleted":
        raise TenantNotFoundError(f"Unknown tenant: {validated_tenant_id}")

    return _parse_quota_settings_json(row["settings_json"])


def _update_quota_settings_with_conn(
    conn: sqlite3.Connection,
    tenant_id: str,
    validated_patch: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT settings_json, status FROM tenants WHERE id = ?",
        (tenant_id,),
    ).fetchone()
    if row is None or row["status"] == "deleted":
        raise TenantNotFoundError(f"Unknown tenant: {tenant_id}")

    raw_existing = _parse_raw_settings_dict(row["settings_json"])
    current = _parse_quota_settings_json(row["settings_json"])
    for key, value in validated_patch.items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value

    # Preserve all non-quota keys (provider settings, feature flags, TXT token) on disk.
    persisted = {
        key: value
        for key, value in raw_existing.items()
        if key not in ALLOWED_QUOTA_SETTINGS_KEYS
    }
    persisted.update(current)

    now = _utc_now()
    conn.execute(
        """UPDATE tenants
           SET settings_json = ?, updated_at = ?
           WHERE id = ?""",
        (json.dumps(persisted, sort_keys=True), now, tenant_id),
    )
    return current


def update_tenant_quota_settings(
    tenant_id: str,
    patch: dict[str, Any],
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Operator/control-plane helper to update plan_tier and usage quota entitlements."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_patch = validate_quota_settings_patch(patch)

    if conn is not None:
        return _update_quota_settings_with_conn(conn, validated_tenant_id, validated_patch)

    with get_control_session(immediate=True) as owned_conn:
        return _update_quota_settings_with_conn(
            owned_conn,
            validated_tenant_id,
            validated_patch,
        )


def redact_secret_value(text: str, *secrets: str | None) -> str:
    """Scrub exact submitted secret values, env master key, and common secret formats from text."""
    if not text:
        return text

    result = str(text)
    candidates: set[str] = set()
    for secret in (*secrets, settings.NEXUS_MASTER_KEY):
        if not secret or not isinstance(secret, str):
            continue
        candidates.add(secret)
        stripped = secret.strip()
        if stripped:
            candidates.add(stripped)
            encoded = quote(stripped, safe="")
            if encoded:
                candidates.add(encoded)

    for candidate in sorted(candidates, key=len, reverse=True):
        if candidate:
            result = result.replace(candidate, "[REDACTED]")

    return redact_text(result)
