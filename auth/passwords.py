"""Argon2id password hashing, strength validation, and timing-safe verification."""

from __future__ import annotations

import secrets
from functools import lru_cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128

_HASHER = PasswordHasher(type=Type.ID)


class PasswordValidationError(ValueError):
    """Raised when a user-supplied password fails policy checks."""


def validate_password_strength(password: str) -> None:
    """Validate password length and basic safety constraints."""
    if not isinstance(password, str):
        raise PasswordValidationError("Password must be a string")

    if "\x00" in password:
        raise PasswordValidationError("Password contains invalid characters")

    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordValidationError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long"
        )

    if len(password) > PASSWORD_MAX_LENGTH:
        raise PasswordValidationError(
            f"Password must be at most {PASSWORD_MAX_LENGTH} characters long"
        )

    if not password.strip():
        raise PasswordValidationError("Password must not be blank")


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    """Compute a valid Argon2id hash once per process for constant-time misses."""
    return _HASHER.hash(secrets.token_urlsafe(24))


def hash_password(password: str) -> str:
    """Validate and hash a password with Argon2id."""
    validate_password_strength(password)
    return _HASHER.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    """Verify a password against an Argon2id hash with constant-time miss behavior.

    When ``password_hash`` is missing (for example, an unknown email address),
    this still executes a full Argon2id verification against a dummy hash so
    response latency does not reveal whether an account exists.
    """
    if not isinstance(password, str) or not password or len(password) > PASSWORD_MAX_LENGTH:
        _run_dummy_verify()
        return False

    if not password_hash:
        _run_dummy_verify(password)
        return False

    try:
        return bool(_HASHER.verify(password_hash, password))
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Return True if an existing Argon2id hash should be upgraded."""
    if not password_hash:
        return False
    try:
        return bool(_HASHER.check_needs_rehash(password_hash))
    except InvalidHashError:
        return True


def _run_dummy_verify(candidate: str | None = None) -> None:
    try:
        _HASHER.verify(_dummy_password_hash(), candidate or "placeholder-mismatch")
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return None
