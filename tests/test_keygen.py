import base64
import json
import subprocess
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)

from common.keygen import (
    generate_deployment_keys,
    generate_ed25519_pair,
    generate_x25519_pair,
    shell_line,
)


def test_generate_ed25519_pair():
    private_pem, public_pem = generate_ed25519_pair()

    private_key = serialization.load_pem_private_key(private_pem.encode("ascii"), password=None)
    public_key = serialization.load_pem_public_key(public_pem.encode("ascii"))

    assert private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ) == public_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )


def test_generate_x25519_pair():
    private_b64, public_b64 = generate_x25519_pair()

    private_key = X25519PrivateKey.from_private_bytes(base64.b64decode(private_b64))
    public_key = X25519PublicKey.from_public_bytes(base64.b64decode(public_b64))

    assert private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ) == public_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )


def test_generate_deployment_keys_and_cli():
    keys = generate_deployment_keys()
    assert set(keys) == {
        "jwt_private_pem",
        "jwt_public_pem",
        "model_private_pem",
        "model_public_pem",
        "backup_private_b64",
        "backup_public_b64",
    }

    result = subprocess.run(
        [sys.executable, "-m", "common.keygen", "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert set(json.loads(result.stdout)) == set(keys)


def test_shell_line_round_trips_through_bash_read():
    keys = generate_deployment_keys()
    result = subprocess.run(
        [sys.executable, "-m", "common.keygen", "--shell"],
        check=True, capture_output=True, text=True,
    )
    fields = result.stdout.split()
    assert len(fields) == 6
    pem = base64.b64decode(fields[0]).decode("ascii")
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert len(shell_line(keys).split()) == 6
