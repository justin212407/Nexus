"""RFC 6238 TOTP two-factor authentication, recovery codes, and MFA challenges."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import struct
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from auth.sessions import format_utc, hash_token, parse_utc, utc_now
from config import settings
from db.control import control_database_path, get_control_session
from tenants.secrets import (
    CIPHERTEXT_PREFIX,
    SecretDecryptionError,
    SecretMasterKeyError,
    _AES_KEY_BYTES,
    _GCM_NONCE_BYTES,
    _GCM_TAG_BYTES,
    _URLSAFE_B64_PATTERN,
    load_master_key,
)
from tenants.slugs import validate_tenant_id

TOTP_DIGITS = 6
TOTP_PERIOD_SECONDS = 30
TOTP_SECRET_BYTES = 20  # 160 bits per RFC 4226 / RFC 6238
TOTP_WINDOW = 1

RECOVERY_CODE_COUNT = 8
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_RECOVERY_PART_LEN = 4

MFA_CHALLENGE_MAX_ATTEMPTS = 5

_DIGITS_PATTERN = re.compile(r"\A[0-9]{6}\Z")
_RECOVERY_RAW_PATTERN = re.compile(r"\A[A-Z0-9]{8}\Z")
_USER_ID_PATTERN = re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")


class TotpError(Exception):
    """Base error for TOTP and MFA operations."""


class TotpAlreadyEnabledError(TotpError):
    """Raised when attempting to enroll or confirm TOTP that is already active."""


class TotpNotEnrolledError(TotpError):
    """Raised when confirming TOTP without a pending enrollment."""


class TotpNotEnabledError(TotpError):
    """Raised when disabling or verifying TOTP when it is not enabled."""


class TotpInvalidCodeError(TotpError):
    """Raised when a supplied TOTP or recovery code is invalid or replayed."""


@dataclass(frozen=True)
class TotpStatus:
    """Non-secret TOTP status for an authenticated user."""

    enabled: bool
    confirmed_at: str | None
    recovery_codes_remaining: int


@dataclass(frozen=True)
class TotpEnrollment:
    """Pending TOTP enrollment secret returned once to the enrolling user."""

    secret: str
    otpauth_uri: str
    issuer: str


@dataclass(frozen=True)
class CreatedMfaChallenge:
    """Newly issued short-lived MFA login challenge."""

    challenge_id: str
    tenant_id: str
    user_id: str
    raw_token: str
    expires_at: str
    expires_in_seconds: int


@dataclass(frozen=True)
class MfaChallengeResult:
    """Outcome of an atomic MFA challenge verification attempt."""

    ok: bool
    challenge_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    method: str | None = None
    locked: bool = False
    reason: str = ""


def _validate_user_id(user_id: str) -> str:
    if not isinstance(user_id, str) or not _USER_ID_PATTERN.fullmatch(user_id):
        raise ValueError("Invalid user_id")
    return user_id


def _build_totp_aad(tenant_id: str, user_id: str, key_version: int) -> bytes:
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)
    if (
        not isinstance(key_version, int)
        or isinstance(key_version, bool)
        or key_version < 1
    ):
        raise ValueError("key_version must be a positive integer")
    return f"totp:{validated_tenant_id}:{validated_user_id}:v{key_version}".encode("utf-8")


def encrypt_totp_secret(
    secret_b32: str,
    *,
    tenant_id: str,
    user_id: str,
    key_version: int = 1,
    master_key: bytes | None = None,
) -> str:
    """Encrypt a base32 TOTP secret using AES-256-GCM bound to tenant, user, and version."""
    if not isinstance(secret_b32, str) or not secret_b32.strip():
        raise ValueError("TOTP secret must not be empty")

    aad = _build_totp_aad(tenant_id, user_id, key_version)
    key = master_key if master_key is not None else load_master_key()
    if not isinstance(key, (bytes, bytearray)) or len(key) != _AES_KEY_BYTES:
        raise SecretMasterKeyError("Master key must be exactly 32 bytes")

    nonce = os.urandom(_GCM_NONCE_BYTES)
    ciphertext_bytes = AESGCM(bytes(key)).encrypt(
        nonce,
        secret_b32.strip().encode("utf-8"),
        aad,
    )
    encoded = base64.urlsafe_b64encode(nonce + ciphertext_bytes).decode("ascii")
    return f"{CIPHERTEXT_PREFIX}{encoded}"


def decrypt_totp_secret(
    ciphertext: str,
    *,
    tenant_id: str,
    user_id: str,
    key_version: int = 1,
    master_key: bytes | None = None,
) -> str:
    """Authenticate and decrypt a stored TOTP secret, failing closed on any tamper."""
    aad = _build_totp_aad(tenant_id, user_id, key_version)

    if not isinstance(ciphertext, str) or not ciphertext.startswith(CIPHERTEXT_PREFIX):
        raise SecretDecryptionError("Unsupported or malformed TOTP secret ciphertext")

    encoded = ciphertext[len(CIPHERTEXT_PREFIX) :]
    if not encoded or not _URLSAFE_B64_PATTERN.fullmatch(encoded):
        raise SecretDecryptionError("Malformed TOTP secret ciphertext")

    try:
        padded = encoded + ("=" * (-len(encoded) % 4))
        blob = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise SecretDecryptionError("Malformed TOTP secret ciphertext") from exc

    if len(blob) < _GCM_NONCE_BYTES + _GCM_TAG_BYTES:
        raise SecretDecryptionError("Malformed TOTP secret ciphertext")

    key = master_key if master_key is not None else load_master_key()
    if not isinstance(key, (bytes, bytearray)) or len(key) != _AES_KEY_BYTES:
        raise SecretMasterKeyError("Master key must be exactly 32 bytes")

    nonce = blob[:_GCM_NONCE_BYTES]
    encrypted_body = blob[_GCM_NONCE_BYTES:]

    try:
        plaintext_bytes = AESGCM(bytes(key)).decrypt(nonce, encrypted_body, aad)
    except (InvalidTag, ValueError) as exc:
        raise SecretDecryptionError(
            "Failed to decrypt TOTP secret; master key mismatch or integrity error"
        ) from exc

    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretDecryptionError("Failed to decode decrypted TOTP secret") from exc


def generate_totp_secret(num_bytes: int = TOTP_SECRET_BYTES) -> str:
    """Generate a base32-encoded TOTP secret with at least 160 bits of entropy."""
    effective_bytes = max(TOTP_SECRET_BYTES, int(num_bytes))
    raw = secrets.token_bytes(effective_bytes)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _decode_base32_secret(secret_b32: str) -> bytes:
    cleaned = re.sub(r"[\s-]+", "", (secret_b32 or "")).upper()
    if not cleaned:
        raise ValueError("TOTP secret must not be empty")
    padded = cleaned + ("=" * (-len(cleaned) % 8))
    try:
        raw = base64.b32decode(padded, casefold=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base32 TOTP secret") from exc
    if len(raw) < TOTP_SECRET_BYTES:
        raise ValueError("TOTP secret must be at least 160 bits")
    return raw


def totp_time_step(
    timestamp: float | None = None,
    *,
    period: int = TOTP_PERIOD_SECONDS,
) -> int:
    """Return the RFC 6238 counter step for the given UNIX timestamp."""
    ts = time.time() if timestamp is None else float(timestamp)
    return int(ts // period)


def generate_totp_code(
    secret_b32: str,
    *,
    timestamp: float | None = None,
    step: int | None = None,
    digits: int = TOTP_DIGITS,
    period: int = TOTP_PERIOD_SECONDS,
) -> str:
    """Compute a 6-digit RFC 6238 TOTP code using HMAC-SHA1."""
    key_bytes = _decode_base32_secret(secret_b32)
    counter = step if step is not None else totp_time_step(timestamp, period=period)
    if counter < 0:
        raise ValueError("TOTP counter step must be non-negative")
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key_bytes, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{truncated % (10 ** digits):0{digits}d}"


def verify_totp_code(
    secret_b32: str,
    code: str,
    *,
    timestamp: float | None = None,
    window: int = TOTP_WINDOW,
    last_used_step: int | None = None,
    digits: int = TOTP_DIGITS,
    period: int = TOTP_PERIOD_SECONDS,
) -> int | None:
    """Verify a TOTP code in constant time across +/- window steps with replay protection.

    Returns the matched integer time step if valid and strictly greater than
    ``last_used_step``, otherwise returns ``None``.
    """
    cleaned = (code or "").strip()
    if digits == 6 and not _DIGITS_PATTERN.fullmatch(cleaned):
        return None
    if len(cleaned) != digits or not cleaned.isascii() or not cleaned.isdigit():
        return None

    current_step = totp_time_step(timestamp, period=period)
    effective_window = max(0, int(window))
    candidate_bytes = cleaned.encode("ascii")

    matched_step: int | None = None
    for step in range(max(0, current_step - effective_window), current_step + effective_window + 1):
        expected = generate_totp_code(
            secret_b32,
            step=step,
            digits=digits,
            period=period,
        ).encode("ascii")
        if hmac.compare_digest(candidate_bytes, expected) and matched_step is None:
            matched_step = step

    if matched_step is None:
        return None
    if last_used_step is not None and matched_step <= int(last_used_step):
        return None
    return matched_step


def build_otpauth_uri(
    issuer: str,
    email: str,
    secret_b32: str,
    *,
    digits: int = TOTP_DIGITS,
    period: int = TOTP_PERIOD_SECONDS,
) -> str:
    """Build a properly URL-encoded otpauth://totp URI for authenticator apps."""
    from urllib.parse import quote, urlencode

    clean_issuer = (issuer or settings.TOTP_ISSUER or "NEXUS").strip() or "NEXUS"
    clean_email = (email or "").strip()
    label = f"{quote(clean_issuer, safe='')}:{quote(clean_email, safe='')}"
    query = urlencode(
        {
            "secret": secret_b32,
            "issuer": clean_issuer,
            "algorithm": "SHA1",
            "digits": str(digits),
            "period": str(period),
        }
    )
    return f"otpauth://totp/{label}?{query}"


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Generate unique single-use recovery codes formatted as XXXX-XXXX."""
    codes: list[str] = []
    seen: set[str] = set()
    target = max(1, int(count))
    while len(codes) < target:
        left = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_PART_LEN))
        right = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_PART_LEN))
        code = f"{left}-{right}"
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def normalize_recovery_code(raw_code: str) -> str | None:
    """Normalize a user-supplied recovery code to canonical XXXX-XXXX form."""
    if not isinstance(raw_code, str):
        return None
    compact = re.sub(r"[\s-]+", "", raw_code.strip()).upper()
    if not _RECOVERY_RAW_PATTERN.fullmatch(compact):
        return None
    return f"{compact[:4]}-{compact[4:]}"


def hash_recovery_code(user_id: str, normalized_code: str) -> str:
    """Return a domain-separated, user-bound SHA-256 digest of a recovery code."""
    return hashlib.sha256(
        f"nexus-totp-recovery:v1:{user_id}:{normalized_code}".encode("utf-8")
    ).hexdigest()


def is_totp_enabled(
    tenant_id: str,
    user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Return True if the user has confirmed TOTP two-factor authentication enabled."""
    sql = "SELECT enabled FROM user_totp WHERE user_id = ? AND tenant_id = ?"
    if conn is not None:
        row = conn.execute(sql, (user_id, tenant_id)).fetchone()
    else:
        if not control_database_path().exists():
            return False
        with get_control_session() as owned_conn:
            row = owned_conn.execute(sql, (user_id, tenant_id)).fetchone()
    return bool(row is not None and int(row["enabled"]) == 1)


def get_totp_status(
    tenant_id: str,
    user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> TotpStatus:
    """Return non-secret TOTP status and remaining recovery code count."""
    def _read(db: sqlite3.Connection) -> TotpStatus:
        row = db.execute(
            """SELECT enabled, confirmed_at
               FROM user_totp
               WHERE user_id = ? AND tenant_id = ?""",
            (user_id, tenant_id),
        ).fetchone()
        if row is None or int(row["enabled"]) != 1:
            return TotpStatus(enabled=False, confirmed_at=None, recovery_codes_remaining=0)
        count_row = db.execute(
            """SELECT COUNT(*) AS remaining
               FROM user_totp_recovery_codes
               WHERE user_id = ? AND tenant_id = ? AND used_at IS NULL""",
            (user_id, tenant_id),
        ).fetchone()
        remaining = int(count_row["remaining"]) if count_row is not None else 0
        return TotpStatus(
            enabled=True,
            confirmed_at=row["confirmed_at"],
            recovery_codes_remaining=remaining,
        )

    if conn is not None:
        return _read(conn)
    if not control_database_path().exists():
        return TotpStatus(enabled=False, confirmed_at=None, recovery_codes_remaining=0)
    with get_control_session() as owned_conn:
        return _read(owned_conn)


def enroll_totp(
    tenant_id: str,
    user_id: str,
    email: str,
    *,
    issuer: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> TotpEnrollment:
    """Generate or replace a pending encrypted TOTP secret for the user."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)
    effective_issuer = (issuer or settings.TOTP_ISSUER or "NEXUS").strip() or "NEXUS"

    # Fail closed before taking a DB write lock if the master key is unavailable.
    master_key = load_master_key()

    def _enroll(db: sqlite3.Connection) -> TotpEnrollment:
        existing = db.execute(
            """SELECT key_version, enabled
               FROM user_totp
               WHERE user_id = ? AND tenant_id = ?""",
            (validated_user_id, validated_tenant_id),
        ).fetchone()
        if existing is not None and int(existing["enabled"]) == 1:
            raise TotpAlreadyEnabledError("TOTP two-factor authentication is already enabled")

        next_version = int(existing["key_version"]) + 1 if existing is not None else 1
        secret_b32 = generate_totp_secret()
        ciphertext = encrypt_totp_secret(
            secret_b32,
            tenant_id=validated_tenant_id,
            user_id=validated_user_id,
            key_version=next_version,
            master_key=master_key,
        )
        now_str = format_utc(utc_now())

        if existing is not None:
            db.execute(
                """UPDATE user_totp
                   SET secret_ciphertext = ?,
                       key_version = ?,
                       enabled = 0,
                       last_used_step = NULL,
                       confirmed_at = NULL,
                       updated_at = ?
                   WHERE user_id = ? AND tenant_id = ? AND enabled = 0""",
                (ciphertext, next_version, now_str, validated_user_id, validated_tenant_id),
            )
        else:
            db.execute(
                """INSERT INTO user_totp
                   (user_id, tenant_id, secret_ciphertext, key_version,
                    enabled, last_used_step, confirmed_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 0, NULL, NULL, ?, ?)""",
                (
                    validated_user_id,
                    validated_tenant_id,
                    ciphertext,
                    next_version,
                    now_str,
                    now_str,
                ),
            )

        return TotpEnrollment(
            secret=secret_b32,
            otpauth_uri=build_otpauth_uri(effective_issuer, email, secret_b32),
            issuer=effective_issuer,
        )

    if conn is not None:
        return _enroll(conn)
    with get_control_session(immediate=True) as owned_conn:
        return _enroll(owned_conn)


def confirm_totp_enrollment(
    tenant_id: str,
    user_id: str,
    code: str,
    *,
    timestamp: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[str]:
    """Validate a 6-digit code against a pending secret, enable TOTP, and issue 8 recovery codes."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)
    master_key = load_master_key()

    def _confirm(db: sqlite3.Connection) -> list[str]:
        row = db.execute(
            """SELECT secret_ciphertext, key_version, enabled
               FROM user_totp
               WHERE user_id = ? AND tenant_id = ?""",
            (validated_user_id, validated_tenant_id),
        ).fetchone()
        if row is None:
            raise TotpNotEnrolledError("No pending TOTP enrollment found")
        if int(row["enabled"]) == 1:
            raise TotpAlreadyEnabledError("TOTP two-factor authentication is already enabled")

        secret_b32 = decrypt_totp_secret(
            row["secret_ciphertext"],
            tenant_id=validated_tenant_id,
            user_id=validated_user_id,
            key_version=int(row["key_version"]),
            master_key=master_key,
        )
        matched_step = verify_totp_code(
            secret_b32,
            code,
            timestamp=timestamp,
            window=TOTP_WINDOW,
            last_used_step=None,
        )
        if matched_step is None:
            raise TotpInvalidCodeError("Invalid TOTP verification code")

        now_str = format_utc(utc_now())
        cursor = db.execute(
            """UPDATE user_totp
               SET enabled = 1,
                   last_used_step = ?,
                   confirmed_at = ?,
                   updated_at = ?
               WHERE user_id = ? AND tenant_id = ? AND enabled = 0""",
            (matched_step, now_str, now_str, validated_user_id, validated_tenant_id),
        )
        if cursor.rowcount != 1:
            raise TotpAlreadyEnabledError("TOTP two-factor authentication is already enabled")

        db.execute(
            "DELETE FROM user_totp_recovery_codes WHERE user_id = ? AND tenant_id = ?",
            (validated_user_id, validated_tenant_id),
        )

        recovery_codes = generate_recovery_codes(RECOVERY_CODE_COUNT)
        for raw_code in recovery_codes:
            code_id = f"trc_{uuid.uuid4().hex[:16]}"
            code_digest = hash_recovery_code(validated_user_id, raw_code)
            db.execute(
                """INSERT INTO user_totp_recovery_codes
                   (id, user_id, tenant_id, code_hash, used_at, created_at)
                   VALUES (?, ?, ?, ?, NULL, ?)""",
                (code_id, validated_user_id, validated_tenant_id, code_digest, now_str),
            )

        return recovery_codes

    if conn is not None:
        return _confirm(conn)
    with get_control_session(immediate=True) as owned_conn:
        return _confirm(owned_conn)


def verify_user_mfa_code(
    tenant_id: str,
    user_id: str,
    *,
    code: str | None = None,
    recovery_code: str | None = None,
    timestamp: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> str | None:
    """Atomically verify a TOTP code (with replay protection) or single-use recovery code.

    Returns ``"totp"`` or ``"recovery_code"`` on success, or ``None`` on failure.
    """
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)

    def _verify(db: sqlite3.Connection) -> str | None:
        row = db.execute(
            """SELECT secret_ciphertext, key_version, enabled, last_used_step
               FROM user_totp
               WHERE user_id = ? AND tenant_id = ?""",
            (validated_user_id, validated_tenant_id),
        ).fetchone()
        if row is None or int(row["enabled"]) != 1:
            return None

        now_str = format_utc(utc_now())

        if code is not None and code.strip():
            secret_b32 = decrypt_totp_secret(
                row["secret_ciphertext"],
                tenant_id=validated_tenant_id,
                user_id=validated_user_id,
                key_version=int(row["key_version"]),
            )
            last_used = (
                int(row["last_used_step"])
                if row["last_used_step"] is not None
                else None
            )
            matched_step = verify_totp_code(
                secret_b32,
                code,
                timestamp=timestamp,
                window=TOTP_WINDOW,
                last_used_step=last_used,
            )
            if matched_step is None:
                return None

            cursor = db.execute(
                """UPDATE user_totp
                   SET last_used_step = ?, updated_at = ?
                   WHERE user_id = ? AND tenant_id = ? AND enabled = 1
                     AND (last_used_step IS NULL OR last_used_step < ?)""",
                (
                    matched_step,
                    now_str,
                    validated_user_id,
                    validated_tenant_id,
                    matched_step,
                ),
            )
            if cursor.rowcount == 1:
                return "totp"
            return None

        if recovery_code is not None and recovery_code.strip():
            normalized = normalize_recovery_code(recovery_code)
            if normalized is None:
                return None
            digest = hash_recovery_code(validated_user_id, normalized)
            cursor = db.execute(
                """UPDATE user_totp_recovery_codes
                   SET used_at = ?
                   WHERE user_id = ? AND tenant_id = ?
                     AND code_hash = ? AND used_at IS NULL""",
                (now_str, validated_user_id, validated_tenant_id, digest),
            )
            if cursor.rowcount == 1:
                return "recovery_code"
            return None

        return None

    if conn is not None:
        return _verify(conn)
    with get_control_session(immediate=True) as owned_conn:
        return _verify(owned_conn)


def disable_totp(
    tenant_id: str,
    user_id: str,
    *,
    code: str | None = None,
    recovery_code: str | None = None,
    keep_session_id: str | None = None,
    timestamp: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[str, int]:
    """Verify an active TOTP/recovery code, atomically delete TOTP state, and revoke other sessions."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)

    def _disable(db: sqlite3.Connection) -> tuple[str, int]:
        row = db.execute(
            "SELECT enabled FROM user_totp WHERE user_id = ? AND tenant_id = ?",
            (validated_user_id, validated_tenant_id),
        ).fetchone()
        if row is None or int(row["enabled"]) != 1:
            raise TotpNotEnabledError("TOTP two-factor authentication is not enabled")

        method = verify_user_mfa_code(
            validated_tenant_id,
            validated_user_id,
            code=code,
            recovery_code=recovery_code,
            timestamp=timestamp,
            conn=db,
        )
        if method is None:
            raise TotpInvalidCodeError("Invalid authentication code")

        now_str = format_utc(utc_now())
        db.execute(
            "DELETE FROM user_totp_recovery_codes WHERE user_id = ? AND tenant_id = ?",
            (validated_user_id, validated_tenant_id),
        )
        db.execute(
            "DELETE FROM user_totp WHERE user_id = ? AND tenant_id = ?",
            (validated_user_id, validated_tenant_id),
        )
        db.execute(
            """UPDATE mfa_challenges
               SET used_at = ?
               WHERE user_id = ? AND tenant_id = ? AND used_at IS NULL""",
            (now_str, validated_user_id, validated_tenant_id),
        )

        if keep_session_id:
            revoked = db.execute(
                """UPDATE sessions
                   SET revoked_at = ?
                   WHERE user_id = ? AND tenant_id = ?
                     AND revoked_at IS NULL AND id != ?""",
                (now_str, validated_user_id, validated_tenant_id, keep_session_id),
            ).rowcount
        else:
            revoked = db.execute(
                """UPDATE sessions
                   SET revoked_at = ?
                   WHERE user_id = ? AND tenant_id = ? AND revoked_at IS NULL""",
                (now_str, validated_user_id, validated_tenant_id),
            ).rowcount

        return method, int(revoked)

    if conn is not None:
        return _disable(conn)
    with get_control_session(immediate=True) as owned_conn:
        return _disable(owned_conn)


def create_mfa_challenge(
    tenant_id: str,
    user_id: str,
    *,
    ttl_seconds: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> CreatedMfaChallenge:
    """Create a short-lived MFA challenge token, storing only its SHA-256 hash."""
    validated_tenant_id = validate_tenant_id(tenant_id)
    validated_user_id = _validate_user_id(user_id)
    effective_ttl = max(
        30,
        int(ttl_seconds if ttl_seconds is not None else settings.MFA_CHALLENGE_TTL_SECONDS),
    )

    raw_token = secrets.token_urlsafe(32)
    token_digest = hash_token(raw_token)
    challenge_id = f"mfa_{uuid.uuid4().hex[:16]}"
    now = utc_now()
    now_str = format_utc(now)
    expires_str = format_utc(now + timedelta(seconds=effective_ttl))

    sql = """INSERT INTO mfa_challenges
             (id, tenant_id, user_id, token_hash, attempts, expires_at, used_at, created_at)
             VALUES (?, ?, ?, ?, 0, ?, NULL, ?)"""
    params = (
        challenge_id,
        validated_tenant_id,
        validated_user_id,
        token_digest,
        expires_str,
        now_str,
    )

    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_control_session(immediate=True) as owned_conn:
            owned_conn.execute(sql, params)

    return CreatedMfaChallenge(
        challenge_id=challenge_id,
        tenant_id=validated_tenant_id,
        user_id=validated_user_id,
        raw_token=raw_token,
        expires_at=expires_str,
        expires_in_seconds=effective_ttl,
    )


def consume_mfa_challenge(
    raw_token: str,
    *,
    expected_tenant_id: str,
    code: str | None = None,
    recovery_code: str | None = None,
    timestamp: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> MfaChallengeResult:
    """Atomically verify TOTP/recovery code and consume an MFA challenge.

    Enforces expiration, tenant binding, max 5 failed attempts, and single-use
    atomic consumption inside ``BEGIN IMMEDIATE``. Failed code attempts commit
    their incremented ``attempts`` counter so brute force cannot roll back state.
    """
    if not raw_token or not expected_tenant_id:
        return MfaChallengeResult(ok=False, reason="invalid_challenge")

    token_digest = hash_token(raw_token.strip())

    def _consume(db: sqlite3.Connection) -> MfaChallengeResult:
        now = utc_now()
        now_str = format_utc(now)

        row = db.execute(
            """SELECT id, tenant_id, user_id, attempts, expires_at, used_at
               FROM mfa_challenges
               WHERE token_hash = ?""",
            (token_digest,),
        ).fetchone()
        if row is None:
            return MfaChallengeResult(ok=False, reason="invalid_challenge")

        challenge_id = row["id"]
        tenant_id = row["tenant_id"]
        user_id = row["user_id"]

        if not hmac.compare_digest(tenant_id, expected_tenant_id):
            return MfaChallengeResult(ok=False, reason="tenant_mismatch")

        if row["used_at"] is not None:
            return MfaChallengeResult(
                ok=False,
                challenge_id=challenge_id,
                tenant_id=tenant_id,
                user_id=user_id,
                reason="already_used",
            )

        if parse_utc(row["expires_at"]) <= now:
            return MfaChallengeResult(
                ok=False,
                challenge_id=challenge_id,
                tenant_id=tenant_id,
                user_id=user_id,
                reason="expired",
            )

        attempts = int(row["attempts"])
        if attempts >= MFA_CHALLENGE_MAX_ATTEMPTS:
            return MfaChallengeResult(
                ok=False,
                challenge_id=challenge_id,
                tenant_id=tenant_id,
                user_id=user_id,
                locked=True,
                reason="max_attempts_exceeded",
            )

        method = verify_user_mfa_code(
            tenant_id,
            user_id,
            code=code,
            recovery_code=recovery_code,
            timestamp=timestamp,
            conn=db,
        )
        if method is None:
            new_attempts = attempts + 1
            db.execute(
                "UPDATE mfa_challenges SET attempts = ? WHERE id = ?",
                (new_attempts, challenge_id),
            )
            return MfaChallengeResult(
                ok=False,
                challenge_id=challenge_id,
                tenant_id=tenant_id,
                user_id=user_id,
                locked=new_attempts >= MFA_CHALLENGE_MAX_ATTEMPTS,
                reason="invalid_code",
            )

        cursor = db.execute(
            """UPDATE mfa_challenges
               SET used_at = ?
               WHERE id = ? AND used_at IS NULL AND attempts < ? AND expires_at > ?""",
            (now_str, challenge_id, MFA_CHALLENGE_MAX_ATTEMPTS, now_str),
        )
        if cursor.rowcount != 1:
            return MfaChallengeResult(
                ok=False,
                challenge_id=challenge_id,
                tenant_id=tenant_id,
                user_id=user_id,
                reason="already_used",
            )

        return MfaChallengeResult(
            ok=True,
            challenge_id=challenge_id,
            tenant_id=tenant_id,
            user_id=user_id,
            method=method,
            reason="ok",
        )

    if conn is not None:
        return _consume(conn)
    with get_control_session(immediate=True) as owned_conn:
        return _consume(owned_conn)
