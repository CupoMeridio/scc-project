"""
FILE: common/model_integrity.py
PURPOSE: Single verification of the model artifacts (SHA-256 of the files + Ed25519 signature of
the manifest), used by the ML service, the Model Repository and the Training Zone.

Fail-closed: a file with no recorded hash, a different hash or a missing/invalid signature
fails the verification. The signature is skipped only when the caller explicitly asks for it
(require_signature=False), which the services do only in the test environment.
"""

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from cryptography.hazmat.primitives import serialization

from common.model_signing import verify_manifest_ed25519

PathLike = Union[str, Path]


class ModelIntegrityError(ValueError):
    """Model artifacts altered, incomplete or unsigned."""


def sha256_file(path: PathLike) -> str:
    """SHA-256 of a file read in 64 KB blocks."""
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def public_pem_from_private(private_pem: str) -> str:
    """Ed25519 public key (PEM) derived from the private key: the trainer uses it to verify."""
    key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")


def verify_model_artifacts(
    onnx_path: PathLike,
    metadata: Mapping[str, Any],
    public_pem: Optional[str],
    require_signature: bool = True,
) -> None:
    """
    Verify model.onnx (and model.onnx.data, when present next to it) against the manifest hashes,
    then the Ed25519 signature of the manifest. Raise ModelIntegrityError at the first problem.
    """
    onnx_path = Path(onnx_path)
    if not onnx_path.is_file():
        raise ModelIntegrityError(f"Model file missing: {onnx_path.name}.")

    integrity = metadata.get("artifacts_integrity") or {}
    expected_onnx = integrity.get("model.onnx", metadata.get("model_sha256", ""))
    if not expected_onnx:
        raise ModelIntegrityError("No SHA-256 hash recorded for model.onnx.")
    if sha256_file(onnx_path).lower() != str(expected_onnx).lower():
        raise ModelIntegrityError("Invalid SHA-256 hash for model.onnx.")

    data_path = onnx_path.with_name(onnx_path.name + ".data")
    if data_path.is_file():
        expected_data = integrity.get("model.onnx.data", "")
        if not expected_data:
            raise ModelIntegrityError("model.onnx.data present but no hash recorded.")
        if sha256_file(data_path).lower() != str(expected_data).lower():
            raise ModelIntegrityError("Invalid SHA-256 hash for model.onnx.data.")

    if not require_signature:
        return
    if not public_pem:
        raise ModelIntegrityError("Signing public key not configured: verification impossible.")
    if not verify_manifest_ed25519(dict(metadata), public_pem):
        raise ModelIntegrityError("Ed25519 manifest signature invalid or missing.")


def verify_model_dir(
    model_dir: PathLike, public_pem: Optional[str], require_signature: bool = True
) -> Dict[str, Any]:
    """Read model_metadata.json from a folder, verify its artifacts and return it."""
    model_dir = Path(model_dir)
    meta_path = model_dir / "model_metadata.json"
    if not meta_path.is_file():
        raise ModelIntegrityError("model_metadata.json missing.")
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ModelIntegrityError(f"model_metadata.json unreadable: {exc}") from exc
    if not isinstance(metadata, dict):
        raise ModelIntegrityError("model_metadata.json is not a JSON object.")
    verify_model_artifacts(model_dir / "model.onnx", metadata, public_pem, require_signature)
    return metadata
