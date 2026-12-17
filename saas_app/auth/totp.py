"""TOTP second factor (RFC 6238): AES-256-GCM encrypted secret, each code usable once."""

import base64
import hmac
import os
import re
import time
from typing import Tuple

import pyotp
import segno
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, status

from saas_app.config import saas_settings
from saas_app.models import User

TOTP_STEP_SECONDS = 30
TOTP_ISSUER = "SCC Glucose"


def mfa_setup_required(user: User) -> bool:
    return user.role in saas_settings.TOTP_REQUIRED_ROLES and not user.totp_enabled


def _totp_cipher() -> AESGCM:
    key = saas_settings.TOTP_ENCRYPTION_KEY
    if len(key) != 64:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Second factor not configured.")
    return AESGCM(bytes.fromhex(key))


def _encrypt_totp_secret(secret: str, user_id: int) -> str:
    # The associated data binds the secret to the user: copied to another row it does not decrypt.
    nonce = os.urandom(12)
    sealed = _totp_cipher().encrypt(nonce, secret.encode("ascii"), f"totp:{user_id}".encode("ascii"))
    return "v1:" + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


def _decrypt_totp_secret(stored: str, user_id: int) -> str:
    raw = base64.urlsafe_b64decode(stored.removeprefix("v1:"))
    return _totp_cipher().decrypt(raw[:12], raw[12:], f"totp:{user_id}".encode("ascii")).decode("ascii")


def begin_totp_enrollment(user: User) -> Tuple[str, str]:
    """
    New secret, stored encrypted and not yet active: returns the otpauth URI and the QR code
    (SVG as a data URI), shown only once. With the second factor already active it refuses,
    so a stolen session cannot replace it.
    """
    if user.totp_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Second factor already active.")
    secret = pyotp.random_base32(32)
    user.totp_secret_enc = _encrypt_totp_secret(secret, user.id)
    user.totp_last_step = None
    uri = pyotp.TOTP(secret).provisioning_uri(name=user.username, issuer_name=TOTP_ISSUER)
    return uri, segno.make(uri, error="m").svg_data_uri(scale=5)


def verify_totp_code(user: User, code: str) -> bool:
    """
    Code of the current step or of the adjacent ones (phone clock off by 30 s).
    The accepted step is stored: the same code, or an earlier one, is not valid again.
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
