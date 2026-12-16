"""Revoca dei token nell'identity store Redis: scrittura dall'IAM, lettura (ACL revocation_ro) nei servizi."""

import contextlib
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import redis
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app.config import saas_settings
from saas_app.models import RevokedToken, ensure_utc

logger = logging.getLogger("saas-api.auth")

# Un client per URL: in IAM la scrittura usa REDIS_URL, nei servizi applicativi la lettura usa
# REDIS_REVOCATION_URL (ACL di sola lettura). Un unico client condiviso userebbe per
# entrambe le operazioni le credenziali della prima chiamata.
_revocation_clients: Dict[str, redis.Redis] = {}
_revocation_lock = threading.Lock()


def _redis_kwargs() -> dict:
    kwargs: dict = {
        "decode_responses": True,
        "socket_connect_timeout": 1.0,
        "socket_timeout": 1.0,
    }
    if saas_settings.REDIS_CA_CERT_PATH:
        kwargs["ssl_ca_certs"] = saas_settings.REDIS_CA_CERT_PATH
        kwargs["ssl_cert_reqs"] = "required"
    return kwargs


def _get_revocation_redis(readonly: bool = True) -> Optional[redis.Redis]:
    """Client Redis dedicato alla revoca (ACL sola lettura `revocation_ro` nei servizi applicativi)."""
    url = (
        saas_settings.REDIS_REVOCATION_URL
        if readonly and saas_settings.REDIS_REVOCATION_URL
        else saas_settings.REDIS_URL
    )
    if not url:
        return None
    with _revocation_lock:
        client = _revocation_clients.get(url)
        if client is None:
            client = _revocation_clients[url] = redis.from_url(url, **_redis_kwargs())
        return client


def reset_revocation_redis() -> None:
    with _revocation_lock:
        for client in _revocation_clients.values():
            with contextlib.suppress(Exception):
                client.close()
        _revocation_clients.clear()


def publish_revoked_jti(jti: str, expires_at: datetime) -> None:
    r = _get_revocation_redis(readonly=False)
    if r is None:
        return
    ttl = max(60, int((expires_at - datetime.now(timezone.utc)).total_seconds()) + 60)
    try:
        r.setex(f"revoked:jti:{jti}", ttl, "1")
    except Exception as exc:
        logger.warning("Impossibile pubblicare revoca JTI su Redis: %s", exc)


def publish_revoked_pwdv(user_id: int, old_pwdv: str) -> None:
    r = _get_revocation_redis(readonly=False)
    if r is None:
        return
    ttl = max(600, saas_settings.JWT_EXPIRE_MINUTES * 60 + 120)
    try:
        r.setex(f"revoked:pwdv:{user_id}:{old_pwdv}", ttl, "1")
    except Exception as exc:
        logger.warning("Impossibile pubblicare invalidazione pwdv su Redis: %s", exc)


def publish_revocations(revoked: List[Tuple[str, datetime]]) -> None:
    """Da chiamare dopo il commit: porta le revoche nell'identity store (effetto immediato)."""
    for jti, expires_at in revoked:
        publish_revoked_jti(jti, expires_at)


# Marcatore scritto dall'IAM quando le revoche sono state ricaricate nell'identity store.
# Sta sotto il prefisso `revoked:` perché i servizi (utente revocation_ro) devono poterlo leggere.
REVOCATIONS_LOADED_KEY = "revoked:loaded"


def reload_revocations_into_identity_store(db: Session) -> int:
    """
    L'identity store non ha volume e dopo un riavvio è vuoto: le revoche ancora valide salvate
    in PostgreSQL vi tornano, poi si scrive il marcatore. Se Redis si riavvia durante il
    caricamento (cambia run_id) il marcatore non si scrive e il caricamento si ripete.
    """
    r = _get_revocation_redis(readonly=False)
    if r is None:
        return 0
    run_id = r.info("server").get("run_id")
    now = datetime.now(timezone.utc)
    rows = db.execute(select(RevokedToken.jti, RevokedToken.expires_at).where(RevokedToken.expires_at > now)).all()
    pipe = r.pipeline(transaction=False)
    for jti, expires_at in rows:
        ttl = max(60, int((ensure_utc(expires_at) - now).total_seconds()) + 60)
        pipe.setex(f"revoked:jti:{jti}", ttl, "1")
    pipe.execute()
    if r.info("server").get("run_id") != run_id:
        raise RuntimeError("identity store riavviato durante il caricamento delle revoche")
    r.set(REVOCATIONS_LOADED_KEY, now.isoformat())
    return len(rows)


def revocations_loaded() -> bool:
    """True se l'identity store contiene il marcatore (o se non è configurato, nei test locali)."""
    r = _get_revocation_redis(readonly=False)
    return r is None or bool(r.exists(REVOCATIONS_LOADED_KEY))


def _check_redis_revocation(payload: dict) -> None:
    r = _get_revocation_redis(readonly=True)
    if r is None:
        return
    jti = str(payload.get("jti", ""))
    sub = str(payload.get("sub", ""))
    pwdv = str(payload.get("pwdv", ""))
    keys = [REVOCATIONS_LOADED_KEY, f"revoked:jti:{jti}"]
    if pwdv:
        keys.append(f"revoked:pwdv:{sub}:{pwdv}")
    try:
        loaded, *values = r.mget(keys)
        if loaded is None:
            # Identity store appena riavviato: finché l'IAM non ha ricaricato le revoche un
            # token revocato sembrerebbe valido, quindi si rifiuta come se fosse irraggiungibile.
            raise RuntimeError("revoche non ancora ricaricate dall'IAM")
        if any(values):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sessione revocata o non più valida.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("[FAIL-CLOSED] Redis revoca non raggiungibile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verifica sessione temporaneamente non disponibile.",
        ) from exc
