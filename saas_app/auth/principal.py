"""Verifica del token di accesso e dependency FastAPI: utente corrente, passi obbligatori, RBAC."""

from typing import Callable, Optional, Union

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app.auth.passwords import password_version
from saas_app.auth.ratelimit import user_rate_limiter
from saas_app.auth.revocation import _check_redis_revocation
from saas_app.auth.tokens import _JWT_ALGORITHM, _get_jwt_public_key
from saas_app.auth.totp import mfa_setup_required
from saas_app.config import STATELESS_AUTH_MODES, saas_settings
from saas_app.db import get_db
from saas_app.iam_client import AuthenticatedUser
from saas_app.models import RevokedToken, User

Principal = Union[User, AuthenticatedUser]


_PASSWORD_CHANGE_ALLOWED_PATHS = frozenset({
    "/api/auth/me",
    "/api/auth/change-password",
    "/api/auth/logout",
    # La verifica per l'Ingress controlla identità, stato e ruolo. Il cambio
    # password obbligatorio lo impongono i servizi, che restituiscono il codice
    # PASSWORD_CHANGE_REQUIRED letto dal frontend: un 403 dell'Ingress lo perderebbe.
    "/api/auth/verify",
})


# Finché un medico o il responsabile non attiva il secondo fattore, l'account raggiunge solo
# le pagine per attivarlo (e per cambiare la password temporanea).
_MFA_SETUP_ALLOWED_PATHS = _PASSWORD_CHANGE_ALLOWED_PATHS | {
    "/api/auth/totp/setup",
    "/api/auth/totp/activate",
}


def _enforce_pending_steps(must_change_password: bool, mfa_setup: bool, request_path: str) -> None:
    """Prima il cambio della password temporanea, poi l'attivazione del secondo fattore."""
    if must_change_password and request_path not in _PASSWORD_CHANGE_ALLOWED_PATHS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "PASSWORD_CHANGE_REQUIRED",
                "message": "È necessario cambiare la password prima di continuare.",
            },
        )
    if mfa_setup and request_path not in _MFA_SETUP_ALLOWED_PATHS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "MFA_SETUP_REQUIRED",
                "message": "Attiva il secondo fattore (TOTP) prima di continuare.",
            },
        )


def _extract_raw_token(request: Request) -> Optional[str]:
    """Solo cookie HttpOnly. Bearer rimosso."""
    return request.cookies.get(saas_settings.COOKIE_NAME)


def decode_token_locally(raw_token: str, db: Optional[Session] = None) -> dict:
    """Verifica locale della firma asimmetrica EdDSA tramite chiave pubblica + stato revoca."""
    try:
        payload = jwt.decode(
            raw_token,
            _get_jwt_public_key(),
            algorithms=[_JWT_ALGORITHM],
        )
        jti = payload.get("jti")
        if not jti or not payload.get("sub") or not payload.get("role"):
            raise ValueError("Missing claims")
        if "typ" in payload:
            # Cookie del browser noto o di login a metà: firmati con la stessa chiave, non sono sessioni.
            raise ValueError("Not an access token")
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token non valido o scaduto.",
        ) from None

    _check_redis_revocation(payload)
    if db is not None and saas_settings.SERVICE_MODE in ("all", "iam"):
        revoked = db.execute(select(RevokedToken.id).where(RevokedToken.jti == jti)).first()
        if revoked is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sessione revocata.",
            )
    return payload


def verify_stateless_principal(raw_token: str, request_path: str) -> AuthenticatedUser:
    """Verifica autonoma nei servizi paziente, medico e manager: nessuna chiamata HTTP all'IAM (V1)."""
    payload = decode_token_locally(raw_token, db=None)
    must_change = bool(payload.get("mcp", False))
    _enforce_pending_steps(must_change, bool(payload.get("mfs", False)), request_path)
    return AuthenticatedUser(
        id=int(payload["sub"]),
        username=str(payload["username"]),
        role=str(payload["role"]),
        is_active=True,
        must_change_password=must_change,
    )


def verify_local_user_from_token(raw_token: str, request_path: str, db: Session) -> User:
    """Verifica firma EdDSA, revoca, stato utente, pwdv e cambio password sul DB IAM."""
    payload = decode_token_locally(raw_token, db=db)
    user_id = int(payload["sub"])

    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Utente non trovato.",
        )
    if not user.can_sign_in:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disattivato o non attivo.",
        )
    if payload.get("pwdv") != password_version(user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sessione non più valida. Effettua di nuovo il login.",
        )
    _enforce_pending_steps(user.must_change_password, mfa_setup_required(user), request_path)
    return user


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> Principal:
    raw_token = _extract_raw_token(request)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticazione richiesta (RF01).",
        )
    if saas_settings.SERVICE_MODE in STATELESS_AUTH_MODES:
        principal = verify_stateless_principal(raw_token, request.url.path)
    else:
        principal = verify_local_user_from_token(raw_token, request.url.path, db)
    # Dopo l'autenticazione: la chiave è l'utente verificato, non un valore scelto dal client.
    user_rate_limiter.check_and_record(str(principal.id))
    return principal


def require_roles(*allowed_roles: str) -> Callable[[Principal], Principal]:
    """Dependency RBAC server-side (RF02, RNF08)."""
    allowed = set(allowed_roles)

    def _checker(current_user: Principal = Depends(get_current_user)) -> Principal:
        if current_user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Accesso negato al ruolo '{current_user.role}'.",
            )
        return current_user

    return _checker
