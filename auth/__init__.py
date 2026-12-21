"""Authentication, session management, email verification, and audit logging."""

from auth.audit import record_audit_event
from auth.csrf import validate_csrf_token, verify_csrf, verify_same_origin
from auth.dependencies import (
    AuthenticatedSession,
    get_optional_session,
    require_csrf,
    require_session,
)
from auth.passwords import (
    PasswordValidationError,
    hash_password,
    validate_password_strength,
    verify_password,
)
from auth.sessions import (
    clear_session_cookie,
    create_session,
    hash_token,
    revoke_all_user_sessions,
    revoke_session,
    set_session_cookie,
    validate_session_token,
)
from auth.tokens import (
    PURPOSE_EMAIL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    consume_email_token,
    create_email_token,
)

__all__ = [
    "AuthenticatedSession",
    "PURPOSE_EMAIL_VERIFY",
    "PURPOSE_PASSWORD_RESET",
    "PasswordValidationError",
    "clear_session_cookie",
    "consume_email_token",
    "create_email_token",
    "create_session",
    "get_optional_session",
    "hash_password",
    "hash_token",
    "record_audit_event",
    "require_csrf",
    "require_session",
    "revoke_all_user_sessions",
    "revoke_session",
    "set_session_cookie",
    "validate_csrf_token",
    "validate_password_strength",
    "validate_session_token",
    "verify_csrf",
    "verify_password",
    "verify_same_origin",
]
