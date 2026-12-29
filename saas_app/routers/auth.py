"""
FILE: saas_app/routers/auth.py
PURPOSE: HTTP router for EdDSA authentication (HttpOnly cookies), Redis/DB revocation, 2-step provisioning
         and CGM device tokens.
"""

import secrets
from datetime import datetime, timezone
from typing import List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import (
    _DUMMY_PASSWORD_HASH,
    KNOWN_BROWSER_DAYS,
    MFA_PENDING_MINUTES,
    IssuedSession,
    _extract_raw_token,
    add_audit_event,
    associate_device,
    bearer_token,
    begin_totp_enrollment,
    close_all_sessions,
    close_session,
    create_known_browser_token,
    create_mfa_pending_token,
    decode_token_locally,
    failed_login_tracker,
    generate_temporary_password,
    get_current_user,
    hash_password,
    is_known_browser,
    issue_for_active_device,
    login_rate_limiter,
    mfa_setup_required,
    password_needs_rehash,
    password_version,
    publish_revocations,
    publish_revoked_pwdv,
    read_mfa_pending_token,
    renew_device_token,
    request_id_of,
    revoke_devices,
    rotate_refresh_token,
    start_session,
    verify_local_user_from_token,
    verify_password,
    verify_totp_code,
)
from saas_app.config import saas_settings
from saas_app.db import get_db
from saas_app.models import User
from saas_app.schemas import (
    ChangePasswordRequest,
    DeviceTokenResponse,
    LoginRequest,
    TokenResponse,
    TotpCodeRequest,
    TotpDisableRequest,
    TotpSetupResponse,
    UserInfo,
)

router = APIRouter(prefix="/api/auth", tags=["Authentication & IAM"])

_WEAK_PASSWORDS = {
    "password", "password123", "12345678", "123456789", "qwerty123",
    "admin123", "diabetes", "diabetes123", "paziente123", "medico123",
    "changeme", "letmein123", "welcome123",
    "qwerty", "abc123", "11111111", "00000000", "iloveyou1", "test1234",
    "monkey", "letmein", "dragon", "password1", "iloveyou",
}


def _build_user_info(db: Session, user: User) -> UserInfo:
    patient_code = repo.get_patient_code_by_user_id(db, user.id) if user.role == "patient" else None
    return UserInfo(
        id=user.id,
        username=user.username,
        role=user.role,  # type: ignore[arg-type]
        patient_code=patient_code,
        must_change_password=user.must_change_password,
        totp_enabled=user.totp_enabled,
        mfa_setup_required=mfa_setup_required(user),
    )


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        key=name,
        value=value,
        httponly=True,
        secure=saas_settings.COOKIE_SECURE,
        samesite="strict",
        max_age=max(1, max_age),
        path="/",
    )


def _set_session_cookies(response: Response, issued: IssuedSession) -> None:
    """HttpOnly, Secure, SameSite=Strict cookies: access token and refresh token."""
    _set_cookie(response, saas_settings.COOKIE_NAME, issued.access_token, saas_settings.JWT_EXPIRE_MINUTES * 60)
    remaining = int((issued.session_expires_at - datetime.now(timezone.utc)).total_seconds())
    _set_cookie(response, saas_settings.REFRESH_COOKIE_NAME, issued.refresh_token, remaining)


def _delete_cookie(response: Response, name: str) -> None:
    response.delete_cookie(key=name, path="/", httponly=True, secure=saas_settings.COOKIE_SECURE, samesite="strict")


def _clear_session_cookies(response: Response) -> None:
    for name in (saas_settings.COOKIE_NAME, saas_settings.REFRESH_COOKIE_NAME):
        _delete_cookie(response, name)


def _restart_sessions(db: Session, user: User, request: Request, response: Response, action: str) -> None:
    """
    After a credential change all the sessions started earlier are closed (also on other
    devices) and a new one starts here; the revocations are published after the commit.
    """
    revoked = close_all_sessions(db, user.id)
    issued = start_session(db, user)
    add_audit_event(db, user, action, request_id_of(request))
    db.commit()
    publish_revocations(revoked)
    _set_session_cookies(response, issued)


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> TokenResponse:
    ip = _client_ip(request)
    username = payload.username.strip()

    login_rate_limiter.check_and_record(f"ip:{ip}")
    # Growing delay per account (not a lockout): a browser already used by the account is exempt.
    known_browser = is_known_browser(request.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME), username)
    failed_login_tracker.check(username, known_browser)

    user = repo.get_user_by_username(db, username)

    if user is None:
        verify_password(payload.password, _DUMMY_PASSWORD_HASH)
        failed_login_tracker.record_failure(username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    if not verify_password(payload.password, user.password_hash):
        failed_login_tracker.record_failure(username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )
    if password_needs_rehash(user.password_hash):
        # bcrypt hash (or Argon2id with outdated parameters) rewritten as Argon2id.
        user.password_hash = hash_password(payload.password)

    if user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled. Contact the administrator.",
        )

    if user.totp_enabled:
        # Correct password: the session starts only after the TOTP code. The failed-attempt
        # counter is not reset yet, otherwise whoever knows the password
        # could try codes without delay.
        db.commit()
        _set_cookie(response, saas_settings.MFA_COOKIE_NAME, create_mfa_pending_token(user), MFA_PENDING_MINUTES * 60)
        return TokenResponse(mfa_required=True)

    return _complete_login(db, user, request, response)


def _complete_login(db: Session, user: User, request: Request, response: Response) -> TokenResponse:
    failed_login_tracker.record_success(user.username)
    issued = start_session(db, user)
    add_audit_event(db, user, "LOGIN", request_id_of(request))
    db.commit()

    _set_session_cookies(response, issued)
    _set_cookie(response, saas_settings.KNOWN_BROWSER_COOKIE_NAME, create_known_browser_token(user),
                KNOWN_BROWSER_DAYS * 24 * 3600)
    return TokenResponse(
        expires_in_minutes=saas_settings.JWT_EXPIRE_MINUTES,
        user=_build_user_info(db, user),
    )


@router.post("/login/totp", response_model=TokenResponse)
def login_totp(
    payload: TotpCodeRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """Second login step: the TOTP code, with the cookie left by the first step."""
    login_rate_limiter.check_and_record(f"ip:{_client_ip(request)}")
    user_id, pwdv = read_mfa_pending_token(request.cookies.get(saas_settings.MFA_COOKIE_NAME))
    user = db.get(User, user_id)
    if user is None or not user.can_sign_in or password_version(user.password_hash) != pwdv:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login expired: enter the password again.")
    known_browser = is_known_browser(request.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME), user.username)
    failed_login_tracker.check(user.username, known_browser)
    if not verify_totp_code(user, payload.code):
        failed_login_tracker.record_failure(user.username)
        add_audit_event(db, user, "TOTP_FAILED", request_id_of(request))
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid code.")
    _delete_cookie(response, saas_settings.MFA_COOKIE_NAME)
    return _complete_login(db, user, request, response)


@router.post("/totp/setup", response_model=TotpSetupResponse)
def totp_setup(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TotpSetupResponse:
    """New TOTP secret, shown only once as a QR code; it becomes active with /totp/activate."""
    uri, qr = begin_totp_enrollment(current_user)
    add_audit_event(db, current_user, "TOTP_SETUP_STARTED", request_id_of(request))
    db.commit()
    return TotpSetupResponse(otpauth_uri=uri, qr_svg_data_uri=qr)


@router.post("/totp/activate")
def totp_activate(
    payload: TotpCodeRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """First correct code: the second factor is active and the session restarts without restrictions."""
    if current_user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Second factor already active.")
    if not verify_totp_code(current_user, payload.code):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid code: try again.")
    current_user.totp_enabled = True
    # The other sessions started without the second factor.
    _restart_sessions(db, current_user, request, response, "TOTP_ENABLED")
    return {"status": "totp_enabled"}


@router.post("/totp/disable")
def totp_disable(
    payload: TotpDisableRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Only where the second factor is optional (patients), with password and code."""
    if current_user.role in saas_settings.TOTP_REQUIRED_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The second factor is mandatory for this role.")
    if not current_user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Second factor not active.")
    if not verify_password(payload.password, current_user.password_hash) or not verify_totp_code(current_user, payload.code):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password or code.")
    current_user.totp_enabled = False
    current_user.totp_secret_enc = None
    current_user.totp_last_step = None
    add_audit_event(db, current_user, "TOTP_DISABLED", request_id_of(request))
    db.commit()
    return {"status": "totp_disabled"}


@router.post("/change-password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not verify_password(payload.old_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password not correct.",
        )
    if payload.new_password == payload.old_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The new password must differ from the current one.",
        )
    if payload.new_password.lower() in _WEAK_PASSWORDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password too common: choose a stronger one.",
        )

    old_pwdv = password_version(current_user.password_hash)
    current_user.password_hash = hash_password(payload.new_password)
    current_user.must_change_password = False
    _restart_sessions(db, current_user, request, response, "PASSWORD_CHANGED")
    publish_revoked_pwdv(current_user.id, old_pwdv)
    return {"status": "password_changed"}


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    raw_token = _extract_raw_token(request)
    revoked: List[Tuple[str, datetime]] = []
    if raw_token:
        payload = decode_token_locally(raw_token, db)
        if payload.get("sid"):
            revoked = close_session(db, str(payload["sid"]))
        jti = str(payload["jti"])
        if jti not in {revoked_jti for revoked_jti, _ in revoked}:
            exp_ts = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
            repo.revoke_jti(db, jti, exp_ts)
            revoked.append((jti, exp_ts))
    add_audit_event(db, current_user, "LOGOUT", request_id_of(request))
    db.commit()
    publish_revocations(revoked)

    _clear_session_cookies(response)
    return {"status": "logged_out"}


@router.post("/refresh")
def refresh_session(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    """
    New access token from the refresh token (cookie). The refresh token is single-use and is
    replaced at every use; an already used one presented again closes the whole session.
    """
    user, issued = rotate_refresh_token(db, request.cookies.get(saas_settings.REFRESH_COOKIE_NAME))
    add_audit_event(db, user, "SESSION_REFRESHED", request_id_of(request))
    db.commit()
    _set_session_cookies(response, issued)
    return {"status": "refreshed", "expires_in_minutes": saas_settings.JWT_EXPIRE_MINUTES}


@router.get("/verify", include_in_schema=False)
def verify_for_gateway(
    role: Literal["patient", "doctor", "manager"],
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """
    Identity and role verification requested by the load balancer (point 11, cloud_mechanisms).

    Ingress NGINX calls this endpoint (annotation `auth-url`) before forwarding a
    request to /api/patient, /api/doctor or /api/manager, passing the session cookie and
    the role required by that path:
      200 -> valid session, active account and correct role: NGINX forwards the request;
      401 -> no valid session, revoked token or disabled account;
      403 -> valid session but different role: a patient does not reach the manager service.
    It does not use get_current_user, so it does not count in the per-user rate limit: otherwise every
    request would weigh twice. The services perform their own checks anyway.
    """
    raw_token = _extract_raw_token(request)
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    try:
        user = verify_local_user_from_token(raw_token, request.url.path, db)
    except HTTPException as exc:
        if exc.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
            # Disabled account included: for the gateway it is an invalid session, so the
            # frontend takes the user back to the login.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid session or account not active.",
            ) from exc
        raise
    if user.role != role:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Role not authorised for this service.")
    # 200 (not 204): the Ingress cache (auth-cache-duration) stores this code.
    return {"status": "ok"}


@router.get("/me", response_model=UserInfo)
def me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> UserInfo:
    return _build_user_info(db, current_user)


@router.post("/device/renew", response_model=DeviceTokenResponse)
def renew_device(
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> DeviceTokenResponse:
    """
    A CGM device renews its token before the expiry by presenting the current one
    (Authorization: Bearer). The new token is issued only while the device is still
    associated with its patient: a revoked device can no longer renew.
    """
    token, expires_at = renew_device_token(db, bearer_token(authorization))
    return DeviceTokenResponse(device_token=token, expires_at=expires_at)


# -----------------------------------------------------------------------------
# Internal patient provisioning endpoints (ONLY doctor service -> iam with X-Provision-Token)
# Zero PII lookups, zero DELETE endpoints on patients (two-step creation V1). The same channel
# associates, replaces and revokes the patients' CGM devices.
# -----------------------------------------------------------------------------
class _InternalProvisionPatientRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    idempotency_key: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class _InternalActivatePatientRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


def _require_provision_caller(
    x_provision_token: Optional[str] = Header(default=None),
    x_forwarded_proto: Optional[str] = Header(default=None),
) -> None:
    if x_forwarded_proto:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Internal endpoint not reachable from outside.",
        )
    expected = saas_settings.IAM_PROVISION_TOKEN
    if not expected or not x_provision_token or not secrets.compare_digest(x_provision_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid IAM provisioning token.",
        )


@router.post("/internal/patients/provision", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def internal_provision_patient_account(
    payload: _InternalProvisionPatientRequest,
    _: None = Depends(_require_provision_caller),
    db: Session = Depends(get_db),
) -> dict:
    existing_by_key = db.execute(
        select(User).where(User.provision_key == payload.idempotency_key)
    ).scalar_one_or_none()
    if existing_by_key is not None:
        if existing_by_key.status != "pending" or existing_by_key.username != payload.username:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Provisioning key already used.")
        temporary_password = generate_temporary_password()
        existing_by_key.password_hash = hash_password(temporary_password)
        db.commit()
        return {"user_id": existing_by_key.id, "temporary_password": temporary_password}

    temporary_password = generate_temporary_password()
    new_user = User(
        username=payload.username,
        password_hash=hash_password(temporary_password),
        role="patient",
        must_change_password=True,
        status="pending",
        provision_key=payload.idempotency_key,
    )
    db.add(new_user)
    try:
        db.commit()
        db.refresh(new_user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already registered.",
        ) from exc
    return {"user_id": new_user.id, "temporary_password": temporary_password}


@router.post("/internal/patients/{user_id}/activate", include_in_schema=False)
def internal_activate_patient_account(
    user_id: int,
    payload: _InternalActivatePatientRequest,
    _: None = Depends(_require_provision_caller),
    db: Session = Depends(get_db),
) -> dict:
    user = db.execute(
        select(User).where(User.id == user_id, User.role == "patient")
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pending account not found.")
    if user.provision_key != payload.idempotency_key:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Activation key does not match.")
    if user.status != "active":
        user.status = "active"
    # The patient's CGM device is associated at registration and receives its first token.
    # A repeated activation issues a new token for the same device.
    patient = repo.get_patient_ref_by_user_id(db, user.id)
    if patient is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient profile not found.")
    _, device_token, expires_at = issue_for_active_device(db, patient)
    db.commit()
    return {
        "status": "active",
        "user_id": user.id,
        "device_token": device_token,
        "device_token_expires_at": expires_at.isoformat(),
    }


@router.post("/internal/patients/{patient_id}/device", include_in_schema=False)
def internal_replace_device(
    patient_id: int,
    _: None = Depends(_require_provision_caller),
    db: Session = Depends(get_db),
) -> dict:
    """New device for a patient (lost or replaced device): the previous one is revoked."""
    patient = repo.get_patient_ref_by_id(db, patient_id)
    if patient is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    _, device_token, expires_at = associate_device(db, patient)
    db.commit()
    return {"device_token": device_token, "device_token_expires_at": expires_at.isoformat()}


@router.post("/internal/patients/{patient_id}/device/revoke", include_in_schema=False)
def internal_revoke_device(
    patient_id: int,
    _: None = Depends(_require_provision_caller),
    db: Session = Depends(get_db),
) -> dict:
    """Remove the association of the patient's device: its samples are discarded from now on."""
    if repo.get_patient_ref_by_id(db, patient_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    revoked = revoke_devices(db, patient_id)
    db.commit()
    return {"revoked": revoked}
