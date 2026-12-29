"""Token revocation in the Redis identity store: written by the IAM, read (ACL revocation_ro) by the services."""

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

# One client per URL: in the IAM writes use REDIS_URL, in the application services reads use
# REDIS_REVOCATION_URL (read-only ACL). A single shared client would use for both
# operations the credentials of the first call.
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
    """Redis client dedicated to revocation (read-only ACL `revocation_ro` in the application services)."""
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
        logger.warning("Cannot publish the JTI revocation on Redis: %s", exc)


def publish_revoked_pwdv(user_id: int, old_pwdv: str) -> None:
    r = _get_revocation_redis(readonly=False)
    if r is None:
        return
    ttl = max(600, saas_settings.JWT_EXPIRE_MINUTES * 60 + 120)
    try:
        r.setex(f"revoked:pwdv:{user_id}:{old_pwdv}", ttl, "1")
    except Exception as exc:
        logger.warning("Cannot publish the pwdv invalidation on Redis: %s", exc)


def publish_revocations(revoked: List[Tuple[str, datetime]]) -> None:
    """To be called after the commit: pushes the revocations into the identity store (immediate effect)."""
    for jti, expires_at in revoked:
        publish_revoked_jti(jti, expires_at)


# Marker written by the IAM once the revocations have been reloaded into the identity store.
# It sits under the `revoked:` prefix because the services (user revocation_ro) must be able to read it.
REVOCATIONS_LOADED_KEY = "revoked:loaded"


def reload_revocations_into_identity_store(db: Session) -> int:
    """
    The identity store has no volume and is empty after a restart: the still-valid revocations
    stored in PostgreSQL are loaded back, then the marker is written. If Redis restarts during the
    load (run_id changes) the marker is not written and the load is repeated.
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
        raise RuntimeError("identity store restarted while loading the revocations")
    r.set(REVOCATIONS_LOADED_KEY, now.isoformat())
    return len(rows)


def revocations_loaded() -> bool:
    """True if the identity store holds the marker (or if it is not configured, in local tests)."""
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
            # Identity store just restarted: until the IAM has reloaded the revocations a
            # revoked token would look valid, so it is refused as if Redis were unreachable.
            raise RuntimeError("revocations not yet reloaded by the IAM")
        if any(values):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session revoked or no longer valid.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("[FAIL-CLOSED] Revocation Redis unreachable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session verification temporarily unavailable.",
        ) from exc
