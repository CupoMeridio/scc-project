"""SaaS IAM: HttpOnly cookies, EdDSA JWT with revocation on Redis, rate limiting, TOTP, RBAC, audit.

The package exposes here the names used by the rest of the code; each submodule has a single responsibility:
passwords, ratelimit, revocation, totp, tokens, sessions, principal (verification and RBAC), audit.
To replace a function in tests, patch the submodule that uses it, not the package.
"""

from saas_app.auth.audit import (
    add_audit_event,
    request_id_of,
)
from saas_app.auth.passwords import (
    _DUMMY_PASSWORD_HASH,
    generate_device_key,
    generate_temporary_password,
    hash_device_key,
    hash_password,
    password_needs_rehash,
    password_version,
    verify_password,
)
from saas_app.auth.principal import (
    Principal,
    _extract_raw_token,
    decode_token_locally,
    get_current_user,
    require_roles,
    verify_local_user_from_token,
)
from saas_app.auth.ratelimit import (
    FailedLoginTracker,
    failed_login_tracker,
    login_rate_limiter,
    meal_rate_limiter,
    reset_rate_limiters,
)
from saas_app.auth.revocation import (
    REVOCATIONS_LOADED_KEY,
    _get_revocation_redis,
    publish_revocations,
    publish_revoked_pwdv,
    reload_revocations_into_identity_store,
    reset_revocation_redis,
    revocations_loaded,
)
from saas_app.auth.sessions import (
    IssuedSession,
    close_all_sessions,
    close_session,
    rotate_refresh_token,
    start_session,
)
from saas_app.auth.tokens import (
    KNOWN_BROWSER_DAYS,
    MFA_PENDING_MINUTES,
    create_known_browser_token,
    create_mfa_pending_token,
    is_known_browser,
    read_mfa_pending_token,
)
from saas_app.auth.totp import (
    begin_totp_enrollment,
    mfa_setup_required,
    verify_totp_code,
)

__all__ = [
    "_DUMMY_PASSWORD_HASH",
    "generate_device_key",
    "generate_temporary_password",
    "hash_device_key",
    "hash_password",
    "password_needs_rehash",
    "password_version",
    "verify_password",
    "failed_login_tracker",
    "FailedLoginTracker",
    "login_rate_limiter",
    "meal_rate_limiter",
    "reset_rate_limiters",
    "_get_revocation_redis",
    "publish_revocations",
    "publish_revoked_pwdv",
    "reload_revocations_into_identity_store",
    "reset_revocation_redis",
    "revocations_loaded",
    "REVOCATIONS_LOADED_KEY",
    "begin_totp_enrollment",
    "mfa_setup_required",
    "verify_totp_code",
    "create_known_browser_token",
    "create_mfa_pending_token",
    "is_known_browser",
    "KNOWN_BROWSER_DAYS",
    "MFA_PENDING_MINUTES",
    "read_mfa_pending_token",
    "close_all_sessions",
    "close_session",
    "IssuedSession",
    "rotate_refresh_token",
    "start_session",
    "decode_token_locally",
    "_extract_raw_token",
    "get_current_user",
    "Principal",
    "require_roles",
    "verify_local_user_from_token",
    "add_audit_event",
    "request_id_of",
]
