"""Sessioni: token di accesso brevi e refresh token monouso, conservati solo come hash."""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth.revocation import publish_revocations
from saas_app.auth.tokens import create_access_token
from saas_app.config import saas_settings
from saas_app.models import AuditLog, RefreshToken, User, ensure_utc

logger = logging.getLogger("saas-api.auth")

REFRESH_REUSE_GRACE_SECONDS = 10


@dataclass
class IssuedSession:
    access_token: str
    access_jti: str
    access_expires_at: datetime
    refresh_token: str
    session_expires_at: datetime


def _hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _issue_token_pair(db: Session, user: User, session_id: str, session_expires_at: datetime) -> IssuedSession:
    access, jti, access_exp = create_access_token(user, session_id)
    raw_refresh = secrets.token_urlsafe(32)
    db.add(RefreshToken(
        session_id=session_id,
        user_id=user.id,
        token_hash=_hash_refresh_token(raw_refresh),
        access_jti=jti,
        access_expires_at=access_exp,
        expires_at=session_expires_at,
    ))
    return IssuedSession(access, jti, access_exp, raw_refresh, session_expires_at)


def start_session(db: Session, user: User) -> IssuedSession:
    """Nuova sessione al login: termina al più tardi REFRESH_SESSION_HOURS dopo."""
    session_end = datetime.now(timezone.utc) + timedelta(hours=saas_settings.REFRESH_SESSION_HOURS)
    return _issue_token_pair(db, user, secrets.token_hex(16), session_end)


def _close_sessions(db: Session, rows: List[RefreshToken]) -> List[Tuple[str, datetime]]:
    """Cancella i refresh token e revoca i token di accesso ancora validi emessi con essi."""
    now = datetime.now(timezone.utc)
    revoked: List[Tuple[str, datetime]] = []
    for row in rows:
        access_exp = ensure_utc(row.access_expires_at)
        if access_exp > now:
            repo.revoke_jti(db, row.access_jti, access_exp)
            revoked.append((row.access_jti, access_exp))
        db.delete(row)
    return revoked


def close_session(db: Session, session_id: str) -> List[Tuple[str, datetime]]:
    rows = list(db.execute(select(RefreshToken).where(RefreshToken.session_id == session_id)).scalars())
    return _close_sessions(db, rows)


def close_all_sessions(db: Session, user_id: int) -> List[Tuple[str, datetime]]:
    rows = list(db.execute(select(RefreshToken).where(RefreshToken.user_id == user_id)).scalars())
    return _close_sessions(db, rows)


def rotate_refresh_token(db: Session, raw_refresh: Optional[str]) -> Tuple[User, IssuedSession]:
    """
    Rinnovo: il refresh token presentato diventa usato e ne nasce uno nuovo della stessa
    sessione, con la stessa scadenza assoluta. Un token già usato ripresentato oltre la
    finestra di tolleranza è stato copiato: l'intera sessione viene chiusa.
    """
    invalid = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sessione non valida o scaduta.")
    if not raw_refresh:
        raise invalid
    row = db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == _hash_refresh_token(raw_refresh))
    ).scalar_one_or_none()
    if row is None:
        raise invalid
    now = datetime.now(timezone.utc)
    if row.used_at is not None:
        if (now - ensure_utc(row.used_at)).total_seconds() <= REFRESH_REUSE_GRACE_SECONDS:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Sessione appena rinnovata.")
        user_id = row.user_id
        revoked = close_session(db, row.session_id)
        db.add(AuditLog(actor_user_id=user_id, actor_role="unknown", action="REFRESH_TOKEN_REUSED",
                        request_id="refresh"))
        db.commit()
        publish_revocations(revoked)
        logger.warning("[SECURITY] Refresh token riutilizzato: sessione chiusa (utente %s).", user_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sessione chiusa per sicurezza.")
    if ensure_utc(row.expires_at) <= now:
        db.delete(row)
        db.commit()
        raise invalid
    user = db.get(User, row.user_id)
    if user is None or not user.can_sign_in:
        revoked = close_session(db, row.session_id)
        db.commit()
        publish_revocations(revoked)
        raise invalid
    row.used_at = now
    issued = _issue_token_pair(db, user, row.session_id, ensure_utc(row.expires_at))
    return user, issued
