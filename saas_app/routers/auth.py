"""
FILE: saas_app/routers/auth.py
RUOLO: Router HTTP per autenticazione EdDSA (cookie HttpOnly), revoca Redis/DB e provisioning 2-step.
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
    add_audit_event,
    begin_totp_enrollment,
    close_all_sessions,
    close_session,
    create_known_browser_token,
    create_mfa_pending_token,
    decode_token_locally,
    _DUMMY_PASSWORD_HASH,
    _extract_raw_token,
    failed_login_tracker,
    generate_temporary_password,
    get_current_user,
    hash_password,
    is_known_browser,
    IssuedSession,
    login_rate_limiter,
    MFA_PENDING_MINUTES,
    mfa_setup_required,
    password_needs_rehash,
    password_version,
    publish_revocations,
    publish_revoked_pwdv,
    read_mfa_pending_token,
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
    """Cookie HttpOnly, Secure, SameSite=Strict: token di accesso e refresh token."""
    _set_cookie(response, saas_settings.COOKIE_NAME, issued.access_token, saas_settings.JWT_EXPIRE_MINUTES * 60)
    remaining = int((issued.session_expires_at - datetime.now(timezone.utc)).total_seconds())
    _set_cookie(response, saas_settings.REFRESH_COOKIE_NAME, issued.refresh_token, remaining)


def _clear_session_cookies(response: Response) -> None:
    for name in (saas_settings.COOKIE_NAME, saas_settings.REFRESH_COOKIE_NAME):
        response.delete_cookie(key=name, path="/", httponly=True, secure=saas_settings.COOKIE_SECURE, samesite="strict")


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
    # Ritardo crescente per account (non un blocco): un browser già usato dall'account ne è esente.
    known_browser = is_known_browser(request.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME), username)
    failed_login_tracker.check(username, known_browser)

    user = repo.get_user_by_username(db, username)

    if user is None:
        verify_password(payload.password, _DUMMY_PASSWORD_HASH)
        failed_login_tracker.record_failure(username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenziali non valide.",
        )

    if not verify_password(payload.password, user.password_hash):
        failed_login_tracker.record_failure(username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenziali non valide.",
        )
    if password_needs_rehash(user.password_hash):
        # Hash bcrypt (o Argon2id con parametri superati) riscritto in Argon2id.
        user.password_hash = hash_password(payload.password)

    if user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenziali non valide.",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disattivato. Contatta l'amministratore.",
        )

    if user.totp_enabled:
        # Password corretta: la sessione parte solo dopo il codice TOTP. Il contatore dei
        # tentativi falliti non si azzera ancora, altrimenti chi conosce la password
        # potrebbe provare codici senza ritardo.
        db.commit()
        _set_cookie(response, saas_settings.MFA_COOKIE_NAME, create_mfa_pending_token(user), MFA_PENDING_MINUTES * 60)
        return TokenResponse(mfa_required=True)

    return _complete_login(db, user, request, response)


def _complete_login(db: Session, user: User, request: Request, response: Response) -> TokenResponse:
    failed_login_tracker.record_success(user.username)
    issued = start_session(db, user)
    add_audit_event(db, user, "LOGIN", getattr(request.state, "request_id", "unknown"))
    db.commit()

    _set_session_cookies(response, issued)
    _set_cookie(response, saas_settings.KNOWN_BROWSER_COOKIE_NAME, create_known_browser_token(user), 30 * 24 * 3600)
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
    """Secondo passo del login: il codice TOTP, con il cookie lasciato dal primo passo."""
    login_rate_limiter.check_and_record(f"ip:{_client_ip(request)}")
    user_id, pwdv = read_mfa_pending_token(request.cookies.get(saas_settings.MFA_COOKIE_NAME))
    user = db.get(User, user_id)
    if user is None or not user.is_active or user.status != "active" or password_version(user.password_hash) != pwdv:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Accesso scaduto: inserisci di nuovo la password.")
    known_browser = is_known_browser(request.cookies.get(saas_settings.KNOWN_BROWSER_COOKIE_NAME), user.username)
    failed_login_tracker.check(user.username, known_browser)
    if not verify_totp_code(user, payload.code):
        failed_login_tracker.record_failure(user.username)
        add_audit_event(db, user, "TOTP_FAILED", getattr(request.state, "request_id", "unknown"))
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Codice non valido.")
    response.delete_cookie(key=saas_settings.MFA_COOKIE_NAME, path="/", httponly=True,
                           secure=saas_settings.COOKIE_SECURE, samesite="strict")
    return _complete_login(db, user, request, response)


@router.post("/totp/setup", response_model=TotpSetupResponse)
def totp_setup(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TotpSetupResponse:
    """Nuovo segreto TOTP, mostrato una sola volta come QR; diventa attivo con /totp/activate."""
    uri, qr = begin_totp_enrollment(current_user)
    add_audit_event(db, current_user, "TOTP_SETUP_STARTED", getattr(request.state, "request_id", "unknown"))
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
    """Primo codice corretto: il secondo fattore è attivo e la sessione riparte senza blocchi."""
    if current_user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Secondo fattore già attivo.")
    if not verify_totp_code(current_user, payload.code):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Codice non valido: riprova.")
    current_user.totp_enabled = True
    # Le altre sessioni sono nate senza secondo fattore: si chiudono tutte, ne parte una nuova qui.
    revoked = close_all_sessions(db, current_user.id)
    issued = start_session(db, current_user)
    add_audit_event(db, current_user, "TOTP_ENABLED", getattr(request.state, "request_id", "unknown"))
    db.commit()
    publish_revocations(revoked)
    _set_session_cookies(response, issued)
    return {"status": "totp_enabled"}


@router.post("/totp/disable")
def totp_disable(
    payload: TotpDisableRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Solo dove il secondo fattore è facoltativo (pazienti), con password e codice."""
    if current_user.role in saas_settings.TOTP_REQUIRED_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Il secondo fattore è obbligatorio per questo ruolo.")
    if not current_user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Secondo fattore non attivo.")
    if not verify_password(payload.password, current_user.password_hash) or not verify_totp_code(current_user, payload.code):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Password o codice non validi.")
    current_user.totp_enabled = False
    current_user.totp_secret_enc = None
    current_user.totp_last_step = None
    add_audit_event(db, current_user, "TOTP_DISABLED", getattr(request.state, "request_id", "unknown"))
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
            detail="Password attuale non corretta.",
        )
    if payload.new_password == payload.old_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La nuova password deve essere diversa da quella attuale.",
        )
    if payload.new_password.lower() in _WEAK_PASSWORDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password troppo comune: scegline una più robusta.",
        )

    old_pwdv = password_version(current_user.password_hash)
    current_user.password_hash = hash_password(payload.new_password)
    current_user.must_change_password = False
    # Tutte le sessioni dell'account (anche su altri dispositivi) si chiudono; ne parte una nuova qui.
    revoked = close_all_sessions(db, current_user.id)
    issued = start_session(db, current_user)
    add_audit_event(db, current_user, "PASSWORD_CHANGED", getattr(request.state, "request_id", "unknown"))
    db.commit()
    publish_revoked_pwdv(current_user.id, old_pwdv)
    publish_revocations(revoked)

    _set_session_cookies(response, issued)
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
    add_audit_event(db, current_user, "LOGOUT", getattr(request.state, "request_id", "unknown"))
    db.commit()
    publish_revocations(revoked)

    _clear_session_cookies(response)
    return {"status": "logged_out"}


@router.post("/refresh")
def refresh_session(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    """
    Nuovo token di accesso dal refresh token (cookie). Il refresh token è monouso e viene
    sostituito a ogni uso; uno già usato ripresentato chiude l'intera sessione.
    """
    user, issued = rotate_refresh_token(db, request.cookies.get(saas_settings.REFRESH_COOKIE_NAME))
    add_audit_event(db, user, "SESSION_REFRESHED", getattr(request.state, "request_id", "unknown"))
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
    Verifica di identità e ruolo richiesta dal load balancer (punto 11, cloud_mechanisms).

    Ingress NGINX chiama questo endpoint (annotation `auth-url`) prima di inoltrare una
    richiesta a /api/patient, /api/doctor o /api/manager, passando il cookie di sessione e
    il ruolo richiesto da quel percorso:
      200 -> sessione valida, account attivo e ruolo corretto: NGINX inoltra la richiesta;
      401 -> nessuna sessione valida, token revocato o account disattivato;
      403 -> sessione valida ma ruolo diverso: un paziente non raggiunge il servizio manager.
    Non usa get_current_user, quindi non conta nel rate limit per utente: altrimenti ogni
    richiesta peserebbe il doppio. I servizi rifanno comunque i propri controlli.
    """
    raw_token = _extract_raw_token(request)
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Autenticazione richiesta.")
    try:
        user = verify_local_user_from_token(raw_token, request.url.path, db)
    except HTTPException as exc:
        if exc.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
            # Account disattivato compreso: per il gateway è una sessione non valida, così il
            # frontend riporta l'utente al login.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sessione non valida o account non attivo.",
            ) from exc
        raise
    if user.role != role:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ruolo non autorizzato per questo servizio.")
    # 200 (non 204): la cache dell'Ingress (auth-cache-duration) memorizza questo codice.
    return {"status": "ok"}


@router.get("/me", response_model=UserInfo)
def me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> UserInfo:
    return _build_user_info(db, current_user)


# -----------------------------------------------------------------------------
# Endpoint interni di provisioning pazienti (SOLO clinical -> iam con X-Provision-Token)
# Zero lookup PII, zero endpoint DELETE su pazienti (creazione in due passi V1).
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
            detail="Endpoint interno non accessibile dall'esterno.",
        )
    expected = saas_settings.IAM_PROVISION_TOKEN
    if not expected or not x_provision_token or not secrets.compare_digest(x_provision_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token di provisioning IAM non valido.",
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
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Chiave di provisioning già utilizzata.")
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
            detail="Username già registrato.",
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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account pending non trovato.")
    if user.provision_key != payload.idempotency_key:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Chiave di attivazione non corrispondente.")
    if user.status != "active":
        user.status = "active"
        db.commit()
    return {"status": "active", "user_id": user.id}
