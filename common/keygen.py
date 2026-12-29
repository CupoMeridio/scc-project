"""Ed25519 key pairs (IAM tokens, model signing) and X25519 key pairs (backups) for deployment and tests.

Used by the deploy scripts: python -m common.keygen --json | --shell
"""

import argparse
import base64
import json
from typing import Sequence

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey


def generate_ed25519_pair() -> tuple[str, str]:
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private_pem, public_pem


def generate_x25519_pair() -> tuple[str, str]:
    private_key = X25519PrivateKey.generate()
    private_raw = private_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    public_raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return (
        base64.b64encode(private_raw).decode("ascii"),
        base64.b64encode(public_raw).decode("ascii"),
    )


def generate_deployment_keys() -> dict[str, str]:
    jwt_private_pem, jwt_public_pem = generate_ed25519_pair()
    model_private_pem, model_public_pem = generate_ed25519_pair()
    backup_private_b64, backup_public_b64 = generate_x25519_pair()
    return {
        "jwt_private_pem": jwt_private_pem,
        "jwt_public_pem": jwt_public_pem,
        "model_private_pem": model_private_pem,
        "model_public_pem": model_public_pem,
        "backup_private_b64": backup_private_b64,
        "backup_public_b64": backup_public_b64,
    }


# Field order of the --shell output, read with `read -r` by deploy_k8s.sh.
SHELL_FIELDS = (
    "jwt_private_pem", "jwt_public_pem",
    "model_private_pem", "model_public_pem",
    "backup_private_b64", "backup_public_b64",
)


def shell_line(keys: dict[str, str]) -> str:
    """One line of space-separated fields; the multi-line PEMs are base64-encoded."""
    return " ".join(
        base64.b64encode(keys[k].encode("ascii")).decode("ascii") if k.endswith("_pem") else keys[k]
        for k in SHELL_FIELDS
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the deployment's cryptographic keys.")
    fmt = parser.add_mutually_exclusive_group(required=True)
    fmt.add_argument("--json", action="store_const", const="json", dest="fmt", help="JSON object (PowerShell)")
    fmt.add_argument("--shell", action="store_const", const="shell", dest="fmt", help="one line for `read -r` (Bash)")
    args = parser.parse_args(argv)

    keys = generate_deployment_keys()
    print(json.dumps(keys) if args.fmt == "json" else shell_line(keys))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
