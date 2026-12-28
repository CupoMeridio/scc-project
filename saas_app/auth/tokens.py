"""EdDSA (Ed25519) signed tokens: access, known browser, login halfway between password and TOTP, CGM device."""

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import HTTPException, status

from saas_app.auth.passwords import password_version
from saas_app.auth.totp import mfa_setup_required
from saas_app.config import saas_settings
from saas_app.models import User

MFA_PENDING_MINUTES = 5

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


KNOWN_BROWSER_DAYS = 30


def _sign_token(claims: dict, lifetime: timedelta) -> Tuple[str, datetime]:
    """EdDSA signature with iat/exp; returns the token and its expiry."""
    now = datetime.now(timezone.utc)
    expires_at = now + lifetime
    payload = {**claims, "iat": int(now.timestamp()), "exp": int(expires_at.timestamp())}
    return jwt.encode(payload, _get_jwt_private_key(), algorithm=_JWT_ALGORITHM), expires_at


def _decode_typed_token(raw: Optional[str], typ: str) -> Optional[dict]:
    """Payload of a signed cookie of the expected type; None if missing, expired, tampered with or of another type."""
    if not raw:
        return None
    try:
        payload = jwt.decode(raw, _get_jwt_public_key(), algorithms=[_JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    return payload if payload.get("typ") == typ else None


def create_known_browser_token(user: User) -> str:
    """Signed cookie issued at every successful login: it identifies a browser already used by the account."""
    claims = {"sub": str(user.id), "usr": user.username, "typ": "known_browser"}
    return _sign_token(claims, timedelta(days=KNOWN_BROWSER_DAYS))[0]


def is_known_browser(raw_token: Optional[str], username: str) -> bool:
    payload = _decode_typed_token(raw_token, "known_browser")
    return payload is not None and payload.get("usr") == username


def create_mfa_pending_token(user: User) -> str:
    """Short cookie between password and code: it only says who passed the first factor."""
    claims = {"typ": "mfa_pending", "sub": str(user.id), "pwdv": password_version(user.password_hash)}
    return _sign_token(claims, timedelta(minutes=MFA_PENDING_MINUTES))[0]


def read_mfa_pending_token(raw: Optional[str]) -> Tuple[int, str]:
    """(user id, password fingerprint) from the cookie; 401 if missing, expired or tampered with."""
    payload = _decode_typed_token(raw, "mfa_pending")
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Login expired: enter the password again.",
        )
    return int(payload["sub"]), str(payload["pwdv"])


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


def create_device_token(device_id: int, patient_id: int, patient_code: str) -> Tuple[str, datetime]:
    """Token of a CGM device: it names the device and its patient and expires after DEVICE_TOKEN_HOURS."""
    claims = {
        "typ": "device",
        "sub": str(device_id),
        "pid": patient_id,
        "pcd": patient_code,
        "jti": uuid.uuid4().hex,
    }
    return _sign_token(claims, timedelta(hours=saas_settings.DEVICE_TOKEN_HOURS))


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    """Token of an `Authorization: Bearer <token>` header (how the CGM devices send theirs)."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


def read_device_token(raw: Optional[str]) -> Optional[dict]:
    """Claims of a valid device token (signature, expiry and type); None otherwise."""
    payload = _decode_typed_token(raw, "device")
    if payload is None or not str(payload.get("sub", "")).isdigit() or not isinstance(payload.get("pid"), int):
        return None
    return payload
