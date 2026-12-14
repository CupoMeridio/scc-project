"""
FILE: saas_app/auth.py
RUOLO: IAM (cookie HttpOnly + JWT EdDSA Ed25519 con JTI/revoca Redis in sola lettura, rate limiter, RBAC, audit).
"""

import base64
import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, Dict, List, Optional, Tuple, Union

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
import jwt
import pyotp
import redis
import segno
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app.config import STATELESS_AUTH_MODES, saas_settings
from saas_app.db import get_db
from saas_app.iam_client import AuthenticatedUser
from saas_app import repositories as repo
from saas_app.models import AuditLog, RefreshToken, RevokedToken, User, ensure_utc

Principal = Union[User, AuthenticatedUser]

logger = logging.getLogger("saas-api.auth")

_JWT_ALGORITHM = "EdDSA"
_cached_priv_pem: Optional[str] = None
_cached_priv_key: Optional[Ed25519PrivateKey] = None
_cached_pub_pem: Optional[str] = None
_cached_pub_key: Optional[Ed25519PublicKey] = None
_key_cache_lock = threading.Lock()


def _get_jwt_private_key():
    global _cached_priv_pem, _cached_priv_key
    pem = saas_settings.JWT_PRIVATE_KEY_PEM
    if pem == _cached_priv_pem and _cached_priv_key is not None:
        return _cached_priv_key
    with _key_cache_lock:
        if pem != _cached_priv_pem or _cached_priv_key is None:
            _cached_priv_key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
            _cached_priv_pem = pem
        return _cached_priv_key


def _get_jwt_public_key():
    global _cached_pub_pem, _cached_pub_key
    pem = saas_settings.JWT_PUBLIC_KEY_PEM
    if pem == _cached_pub_pem and _cached_pub_key is not None:
        return _cached_pub_key
    with _key_cache_lock:
        if pem != _cached_pub_pem or _cached_pub_key is None:
            _cached_pub_key = serialization.load_pem_public_key(pem.encode("utf-8"))
            _cached_pub_pem = pem
        return _cached_pub_key

# Hash fittizio per mitigare timing attack su username inesistenti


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


class RateLimiter:
    """
    Limite a finestra fissa per chiave, con contatore atomico Redis condiviso tra repliche
    (INCR + EXPIRE NX in transazione) e ripiego in memoria se Redis non è raggiungibile.
    In ripiego ogni replica conta da sé: il limite effettivo diventa N volte quello nominale.
    """

    _REDIS_RETRY_INTERVAL = 30.0

    def __init__(
        self,
        prefix: str,
        max_attempts: Union[int, Callable[[], int]],
        window_seconds: int,
        detail: str,
        redis_url: Callable[[], str],
    ):
        self.prefix = prefix
        self._max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.detail = detail
        self._redis_url = redis_url
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._redis: Optional[redis.Redis] = None
        self._last_redis_check: float = 0.0

    @property
    def max_attempts(self) -> int:
        value = self._max_attempts
        return int(value() if callable(value) else value)

    def _get_redis(self) -> Optional[redis.Redis]:
        now = time.monotonic()
        if self._redis is not None:
            try:
                self._redis.ping()
                return self._redis
            except Exception:
                self._redis = None
                self._last_redis_check = now
        if now - self._last_redis_check < self._REDIS_RETRY_INTERVAL:
            return None
        self._last_redis_check = now
        url = self._redis_url()
        if url:
            try:
                self._redis = redis.from_url(url, **_redis_kwargs())
                self._redis.ping()
                return self._redis
            except Exception:
                self._redis = None
        return None

    def _reject(self) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=self.detail,
            headers={"Retry-After": str(self.window_seconds)},
        )

    def check_and_record(self, client_key: str) -> None:
        limit = self.max_attempts
        if limit <= 0:
            return
        r = self._get_redis()
        if r is not None:
            try:
                redis_key = f"{self.prefix}:{client_key}"
                pipe = r.pipeline(transaction=True)
                pipe.incr(redis_key)
                pipe.expire(redis_key, self.window_seconds, nx=True)
                results = pipe.execute()
                if int(results[0]) > limit:
                    raise self._reject()
                return
            except HTTPException:
                raise
            except Exception:
                self._redis = None

        now = time.monotonic()
        with self._lock:
            q = self._hits[client_key]
            while q and (now - q[0]) > self.window_seconds:
                q.popleft()
            if len(q) >= limit:
                raise self._reject()
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
        r = self._get_redis()
        if r is not None:
            try:
                for key in r.scan_iter(f"{self.prefix}:*"):
                    r.delete(key)
            except Exception as exc:
                logger.warning("Reset del rate limiter Redis non riuscito: %s", exc)


# Brute force sul login: 12 tentativi/min per IP e per username (contatore su Redis IAM).
login_rate_limiter = RateLimiter(
    prefix="login_rate",
    max_attempts=12,
    window_seconds=60,
    detail="Troppi tentativi di accesso ravvicinati. Riprova tra un minuto.",
    redis_url=lambda: saas_settings.REDIS_URL,
)


def _ratelimit_redis_url() -> str:
    return saas_settings.REDIS_RATELIMIT_URL or saas_settings.REDIS_URL


# Uso dell'API da parte del singolo utente autenticato: la chiave è l'id utente,
# quindi utenti diversi dietro lo stesso IP (NAT di un ambulatorio) non si bloccano a vicenda.
user_rate_limiter = RateLimiter(
    prefix="ratelimit:user",
    max_attempts=lambda: saas_settings.USER_RATE_LIMIT_PER_MIN,
    window_seconds=60,
    detail="Troppe richieste ravvicinate da questo account. Riprova tra un minuto.",
    redis_url=_ratelimit_redis_url,
)

# Dichiarazione del pasto: ogni richiesta chiama il servizio di previsione.
meal_rate_limiter = RateLimiter(
    prefix="ratelimit:meal",
    max_attempts=lambda: saas_settings.MEAL_RATE_LIMIT_PER_MIN,
    window_seconds=60,
    detail="Troppe dichiarazioni di pasto ravvicinate. Riprova tra un minuto.",
    redis_url=_ratelimit_redis_url,
)


class FailedLoginTracker(RateLimiter):
    """
    Tentativi falliti per account, nell'identity store condiviso tra le repliche IAM.

    Un blocco dopo N errori permetterebbe a chiunque conosca lo username di un medico di
    tenerne l'account bloccato senza conoscere la password. Dopo FREE_FAILURES errori
    consecutivi l'IAM impone invece un ritardo crescente prima di valutare il tentativo
    successivo (1 s, 2 s, 4 s, ... fino a 15 minuti). Il contatore si azzera con un login
    riuscito e scade dopo un'ora senza errori. Il ritardo non si applica a un browser che
    presenta il cookie firmato di un precedente login riuscito dello stesso account.
    """

    FREE_FAILURES = 5
    MAX_DELAY_SECONDS = 900
    COUNTER_TTL_SECONDS = 3600

    def __init__(self) -> None:
        super().__init__(
            prefix="login_fail",
            max_attempts=1,
            window_seconds=self.COUNTER_TTL_SECONDS,
            detail="",
            redis_url=lambda: saas_settings.REDIS_URL,
        )
        self._memory: Dict[str, Tuple[int, float]] = {}

    @classmethod
    def delay_after(cls, failures: int) -> int:
        if failures < cls.FREE_FAILURES:
            return 0
        return min(2 ** (failures - cls.FREE_FAILURES), cls.MAX_DELAY_SECONDS)

    def _read(self, username: str) -> Tuple[int, float]:
        r = self._get_redis()
        if r is not None:
            try:
                data = r.hgetall(f"{self.prefix}:{username}")
                return int(data.get("count", 0)), float(data.get("next_at", 0.0))
            except Exception:
                self._redis = None
        with self._lock:
            return self._memory.get(username, (0, 0.0))

    def check(self, username: str, known_browser: bool) -> None:
        """429 con Retry-After se l'account è nel periodo di attesa e il browser non è noto."""
        if known_browser:
            return
        _, next_at = self._read(username)
        wait = next_at - time.time()
        if wait > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Troppi tentativi falliti per questo account. Riprova tra {int(wait) + 1} secondi.",
                headers={"Retry-After": str(int(wait) + 1)},
            )

    def record_failure(self, username: str) -> int:
        """Conta un errore e fissa il prossimo istante utile; ritorna il ritardo imposto (s)."""
        key = f"{self.prefix}:{username}"
        r = self._get_redis()
        if r is not None:
            try:
                count = int(r.hincrby(key, "count", 1))
                delay = self.delay_after(count)
                pipe = r.pipeline(transaction=True)
                pipe.hset(key, "next_at", time.time() + delay)
                pipe.expire(key, self.COUNTER_TTL_SECONDS)
                pipe.execute()
                return delay
            except Exception:
                self._redis = None
        with self._lock:
            count = self._memory.get(username, (0, 0.0))[0] + 1
            delay = self.delay_after(count)
            self._memory[username] = (count, time.time() + delay)
            return delay

    def record_success(self, username: str) -> None:
        r = self._get_redis()
        if r is not None:
            try:
                r.delete(f"{self.prefix}:{username}")
            except Exception:
                self._redis = None
        with self._lock:
            self._memory.pop(username, None)

    def reset(self) -> None:
        with self._lock:
            self._memory.clear()
        super().reset()


failed_login_tracker = FailedLoginTracker()


def reset_rate_limiters() -> None:
    for limiter in (login_rate_limiter, user_rate_limiter, meal_rate_limiter, failed_login_tracker):
        limiter.reset()


# Argon2id con i parametri minimi raccomandati da OWASP (19 MiB, 2 passate, 1 thread):
# rende lento indovinare le password anche a chi ottiene gli hash, restando sostenibile
# con più login concorrenti nei limiti di memoria dei pod IAM.
_ARGON2 = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_MAX_PASSWORD_BYTES = 72
# Hash fittizio verificato per gli username inesistenti: stessa durata di un login vero.
_DUMMY_PASSWORD_HASH = _ARGON2.hash("dummy-timing-attack-mitigation")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verifica Argon2id; gli hash bcrypt precedenti restano verificabili fino alla riscrittura."""
    raw = plain_password.encode("utf-8")
    if len(raw) > _MAX_PASSWORD_BYTES:
        return False
    if password_hash.startswith("$argon2"):
        try:
            return _ARGON2.verify(password_hash, plain_password)
        except (VerificationError, InvalidHashError):
            return False
    if password_hash.startswith("$2"):
        return bcrypt.checkpw(raw, password_hash.encode("utf-8"))
    return False


def password_needs_rehash(password_hash: str) -> bool:
    """True per hash bcrypt o Argon2id con parametri superati: si riscrivono al login riuscito."""
    return not password_hash.startswith("$argon2") or _ARGON2.check_needs_rehash(password_hash)


def hash_password(raw_password: str) -> str:
    if len(raw_password.encode("utf-8")) > _MAX_PASSWORD_BYTES:
        raise ValueError("La password supera il limite di 72 byte UTF-8.")
    return _ARGON2.hash(raw_password)


KNOWN_BROWSER_DAYS = 30


def _sign_token(claims: dict, lifetime: timedelta) -> Tuple[str, datetime]:
    """Firma EdDSA con iat/exp; ritorna il token e la sua scadenza."""
    now = datetime.now(timezone.utc)
    expires_at = now + lifetime
    payload = {**claims, "iat": int(now.timestamp()), "exp": int(expires_at.timestamp())}
    return jwt.encode(payload, _get_jwt_private_key(), algorithm=_JWT_ALGORITHM), expires_at


def _decode_typed_token(raw: Optional[str], typ: str) -> Optional[dict]:
    """Payload di un cookie firmato del tipo atteso; None se assente, scaduto, alterato o di altro tipo."""
    if not raw:
        return None
    try:
        payload = jwt.decode(raw, _get_jwt_public_key(), algorithms=[_JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    return payload if payload.get("typ") == typ else None


def create_known_browser_token(user: User) -> str:
    """Cookie firmato rilasciato a ogni login riuscito: identifica un browser già usato dall'account."""
    claims = {"sub": str(user.id), "usr": user.username, "typ": "known_browser"}
    return _sign_token(claims, timedelta(days=KNOWN_BROWSER_DAYS))[0]


def is_known_browser(raw_token: Optional[str], username: str) -> bool:
    payload = _decode_typed_token(raw_token, "known_browser")
    return payload is not None and payload.get("usr") == username


def generate_device_key() -> str:
    """Chiave CGM casuale per dispositivo: 32 byte casuali (43 caratteri base64url)."""
    return secrets.token_urlsafe(32)


def hash_device_key(raw_key: str) -> str:
    """Nel DB si salva solo l'hash SHA-256 della chiave dispositivo (regola 17)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_temporary_password() -> str:
    """Password temporanea generata dal server per un nuovo account (16 caratteri base64url)."""
    return secrets.token_urlsafe(12)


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


def mfa_setup_required(user: User) -> bool:
    return user.role in saas_settings.TOTP_REQUIRED_ROLES and not user.totp_enabled


# -----------------------------------------------------------------------------
# Secondo fattore TOTP (RFC 6238): segreto cifrato AES-256-GCM, codice usabile una volta
# -----------------------------------------------------------------------------
TOTP_STEP_SECONDS = 30
TOTP_ISSUER = "SCC Glicemia"
MFA_PENDING_MINUTES = 5


def _totp_cipher() -> AESGCM:
    key = saas_settings.TOTP_ENCRYPTION_KEY
    if len(key) != 64:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Secondo fattore non configurato.")
    return AESGCM(bytes.fromhex(key))


def _encrypt_totp_secret(secret: str, user_id: int) -> str:
    # Il dato associato lega il segreto all'utente: copiato su un'altra riga non si decifra.
    nonce = os.urandom(12)
    sealed = _totp_cipher().encrypt(nonce, secret.encode("ascii"), f"totp:{user_id}".encode("ascii"))
    return "v1:" + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


def _decrypt_totp_secret(stored: str, user_id: int) -> str:
    raw = base64.urlsafe_b64decode(stored.removeprefix("v1:"))
    return _totp_cipher().decrypt(raw[:12], raw[12:], f"totp:{user_id}".encode("ascii")).decode("ascii")


def begin_totp_enrollment(user: User) -> Tuple[str, str]:
    """
    Nuovo segreto, salvato cifrato e non ancora attivo: restituisce l'URI otpauth e il QR
    (SVG in data URI), mostrati una sola volta. Con il secondo fattore già attivo si rifiuta,
    così una sessione rubata non può sostituirlo.
    """
    if user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Secondo fattore già attivo.")
    secret = pyotp.random_base32(32)
    user.totp_secret_enc = _encrypt_totp_secret(secret, user.id)
    user.totp_last_step = None
    uri = pyotp.TOTP(secret).provisioning_uri(name=user.username, issuer_name=TOTP_ISSUER)
    return uri, segno.make(uri, error="m").svg_data_uri(scale=5)


def verify_totp_code(user: User, code: str) -> bool:
    """
    Codice del passo corrente o di quelli adiacenti (orologio del telefono sfasato di 30 s).
    Il passo accettato viene salvato: lo stesso codice, o uno precedente, non vale di nuovo.
    """
    if not user.totp_secret_enc or not re.fullmatch(r"\d{6}", code or ""):
        return False
    totp = pyotp.TOTP(_decrypt_totp_secret(user.totp_secret_enc, user.id))
    current = int(time.time()) // TOTP_STEP_SECONDS
    for step in (current - 1, current, current + 1):
        if user.totp_last_step is not None and step <= user.totp_last_step:
            continue
        if hmac.compare_digest(totp.at(step * TOTP_STEP_SECONDS), code):
            user.totp_last_step = step
            return True
    return False


def create_mfa_pending_token(user: User) -> str:
    """Cookie breve tra password e codice: dice solo chi ha superato il primo fattore."""
    claims = {"typ": "mfa_pending", "sub": str(user.id), "pwdv": password_version(user.password_hash)}
    return _sign_token(claims, timedelta(minutes=MFA_PENDING_MINUTES))[0]


def read_mfa_pending_token(raw: Optional[str]) -> Tuple[int, str]:
    """(id utente, impronta della password) dal cookie; 401 se assente, scaduto o alterato."""
    payload = _decode_typed_token(raw, "mfa_pending")
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Accesso scaduto: inserisci di nuovo la password.",
        )
    return int(payload["sub"]), str(payload["pwdv"])


def password_version(password_hash: str) -> str:
    """Impronta non sensibile dell'hash password: cambia ad ogni cambio password."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def create_access_token(user: User, session_id: Optional[str] = None) -> Tuple[str, str, datetime]:
    jti = uuid.uuid4().hex
    claims = {
        "sub": str(user.id),
        "jti": jti,
        "username": user.username,
        "role": user.role,
        "mcp": bool(user.must_change_password),
        "mfs": mfa_setup_required(user),
        "pwdv": password_version(user.password_hash),
    }
    if session_id:
        claims["sid"] = session_id
    token, expires_at = _sign_token(claims, timedelta(minutes=saas_settings.JWT_EXPIRE_MINUTES))
    return token, jti, expires_at


# -----------------------------------------------------------------------------
# Sessioni: token di accesso brevi + refresh token monouso (conservati solo come hash)
# -----------------------------------------------------------------------------
# Due schede dello stesso browser possono rinnovare quasi insieme: il secondo rinnovo trova
# il token appena usato. Entro questa finestra non è un furto (il cookie nuovo è già nel
# browser) e la sessione non si chiude; oltre, il token è stato copiato.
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


def publish_revocations(revoked: List[Tuple[str, datetime]]) -> None:
    """Da chiamare dopo il commit: porta le revoche nell'identity store (effetto immediato)."""
    for jti, expires_at in revoked:
        publish_revoked_jti(jti, expires_at)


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


def _extract_raw_token(request: Request) -> Optional[str]:
    """Solo cookie HttpOnly. Bearer rimosso."""
    return request.cookies.get(saas_settings.COOKIE_NAME)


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


def request_id_of(request: Request) -> str:
    """Id della richiesta assegnato dal middleware, riportato nell'audit log."""
    return getattr(request.state, "request_id", "unknown")


def add_audit_event(
    db: Session,
    user: Principal,
    action: str,
    request_id: str,
    target_patient_id: Optional[int] = None,
) -> None:
    """Aggiunge AuditLog nella transazione attiva senza commit separati."""
    db.add(
        AuditLog(
            actor_user_id=user.id,
            actor_role=user.role,
            action=action,
            target_patient_id=target_patient_id,
            request_id=request_id,
        )
    )
