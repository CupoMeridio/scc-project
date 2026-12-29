"""
FILE: saas_app/backup_crypto.py
PURPOSE: Authenticated asymmetric encryption of pg_dump backups (X25519 + HKDF-SHA256 + AES-256-GCM, V6).

The cluster holds ONLY the public key (`BACKUP_PUBLIC_KEY_B64`): a compromised pod
cannot decrypt the existing backups, and any tampering with the encrypted file fails
the GCM tag authentication during decryption (`InvalidTag`).
"""

import argparse
import base64
import os
import struct
import sys
from pathlib import Path
from typing import Tuple

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from common.keygen import generate_x25519_pair

_MAGIC = b"SCCBK01\x00"  # 8-byte magic + version
_NONCE_PREFIX_LEN = 8
_CHUNK_SIZE = 64 * 1024


def generate_backup_keypair() -> Tuple[str, str]:
    """Return (private_b64, public_b64) for asymmetric X25519 backups."""
    return generate_x25519_pair()


def _derive_aead_key(shared_secret: bytes, eph_pub_raw: bytes, salt: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"scc-diabetes-pg-backup-v1" + eph_pub_raw,
    ).derive(shared_secret)


def seal_file(in_path: Path, out_path: Path, public_key_b64: str) -> None:
    pub_raw = base64.b64decode(public_key_b64.strip(), validate=True)
    recipient_pub = X25519PublicKey.from_public_bytes(pub_raw)

    eph_priv = X25519PrivateKey.generate()
    eph_pub_raw = eph_priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    salt = os.urandom(16)
    nonce_prefix = os.urandom(_NONCE_PREFIX_LEN)
    key = _derive_aead_key(eph_priv.exchange(recipient_pub), eph_pub_raw, salt)
    aesgcm = AESGCM(key)

    header = _MAGIC + eph_pub_raw + salt + nonce_prefix  # 8 + 32 + 16 + 8 = 64 bytes
    with in_path.open("rb") as src, out_path.open("wb") as dst:
        dst.write(header)
        seq = 0
        while True:
            chunk = src.read(_CHUNK_SIZE)
            if not chunk:
                # Empty authenticated final frame, to prevent silent truncation
                nonce = nonce_prefix + struct.pack(">I", seq)
                aad = header + struct.pack(">II", seq, 1)
                ct = aesgcm.encrypt(nonce, b"", aad)
                dst.write(struct.pack(">IB", len(ct), 1) + ct)
                break
            nonce = nonce_prefix + struct.pack(">I", seq)
            aad = header + struct.pack(">II", seq, 0)
            ct = aesgcm.encrypt(nonce, chunk, aad)
            dst.write(struct.pack(">IB", len(ct), 0) + ct)
            seq += 1


def open_file(in_path: Path, out_path: Path, private_key_b64: str) -> None:
    """Decrypts and authenticates a backup into out_path.

    The plaintext is written to a temporary file next to out_path, which takes its name only
    after the authenticated terminator: a truncated or tampered backup leaves no partial dump
    that could be restored by mistake.
    """
    priv_raw = base64.b64decode(private_key_b64.strip(), validate=True)
    priv = X25519PrivateKey.from_private_bytes(priv_raw)
    tmp_path = out_path.with_name(out_path.name + ".part")
    try:
        _decrypt_to(in_path, tmp_path, priv)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _decrypt_to(in_path: Path, out_path: Path, priv: X25519PrivateKey) -> None:
    with in_path.open("rb") as src, out_path.open("wb") as dst:
        header = src.read(64)
        if len(header) != 64 or header[:8] != _MAGIC:
            raise ValueError("Invalid encrypted backup header.")
        eph_pub_raw = header[8:40]
        salt = header[40:56]
        nonce_prefix = header[56:64]

        eph_pub = X25519PublicKey.from_public_bytes(eph_pub_raw)
        key = _derive_aead_key(priv.exchange(eph_pub), eph_pub_raw, salt)
        aesgcm = AESGCM(key)

        seq = 0
        saw_eof = False
        while True:
            frame_hdr = src.read(5)
            if not frame_hdr:
                break
            if len(frame_hdr) != 5:
                raise ValueError("Backup frame truncated or corrupted.")
            ct_len, is_final = struct.unpack(">IB", frame_hdr)
            ct = src.read(ct_len)
            if len(ct) != ct_len:
                raise ValueError("Incomplete frame payload.")
            nonce = nonce_prefix + struct.pack(">I", seq)
            aad = header + struct.pack(">II", seq, is_final)
            pt = aesgcm.decrypt(nonce, ct, aad)
            if is_final == 1:
                if pt != b"" or src.read(1) != b"":
                    raise ValueError("Trailing data after the authenticated terminator.")
                saw_eof = True
                break
            dst.write(pt)
            seq += 1

        if not saw_eof:
            raise ValueError("Backup truncated: authenticated terminator missing.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authenticated encryption of PostgreSQL backups (X25519+AES-256-GCM).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("keygen", help="Generate a key pair (PRIVATE=<b64> PUBLIC=<b64>).")

    p_seal = sub.add_parser("seal", help="Encrypt a dump file using only the public key.")
    p_seal.add_argument("--in", dest="src", required=True, type=Path)
    p_seal.add_argument("--out", dest="dst", required=True, type=Path)
    p_seal.add_argument("--public-key", default=os.getenv("BACKUP_PUBLIC_KEY_B64", ""))

    p_open = sub.add_parser("open", help="Decrypt and authenticate a backup using the private key.")
    p_open.add_argument("--in", dest="src", required=True, type=Path)
    p_open.add_argument("--out", dest="dst", required=True, type=Path)
    p_open.add_argument("--private-key", default=os.getenv("BACKUP_PRIVATE_KEY_B64", ""))

    args = parser.parse_args(argv)
    if args.cmd == "keygen":
        priv_b64, pub_b64 = generate_backup_keypair()
        print(f"BACKUP_PRIVATE_KEY_B64={priv_b64}")
        print(f"BACKUP_PUBLIC_KEY_B64={pub_b64}")
        return 0
    if args.cmd == "seal":
        if not args.public_key:
            print("BACKUP_PUBLIC_KEY_B64 missing.", file=sys.stderr)
            return 2
        seal_file(args.src, args.dst, args.public_key)
        return 0
    if args.cmd == "open":
        if not args.private_key:
            print("BACKUP_PRIVATE_KEY_B64 missing.", file=sys.stderr)
            return 2
        open_file(args.src, args.dst, args.private_key)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
