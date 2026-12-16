"""Hash delle password (Argon2id, bcrypt solo in lettura) e segreti generati dal server."""

import hashlib
import secrets

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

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


def generate_device_key() -> str:
    """Chiave CGM casuale per dispositivo: 32 byte casuali (43 caratteri base64url)."""
    return secrets.token_urlsafe(32)


def hash_device_key(raw_key: str) -> str:
    """Nel DB si salva solo l'hash SHA-256 della chiave dispositivo (regola 17)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_temporary_password() -> str:
    """Password temporanea generata dal server per un nuovo account (16 caratteri base64url)."""
    return secrets.token_urlsafe(12)


def password_version(password_hash: str) -> str:
    """Impronta non sensibile dell'hash password: cambia ad ogni cambio password."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]
