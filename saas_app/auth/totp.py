"""Secondo fattore TOTP (RFC 6238): segreto cifrato AES-256-GCM, codice usabile una volta."""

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
TOTP_ISSUER = "SCC Glicemia"


def mfa_setup_required(user: User) -> bool:
    return user.role in saas_settings.TOTP_REQUIRED_ROLES and not user.totp_enabled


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
