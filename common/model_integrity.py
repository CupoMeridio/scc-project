"""
FILE: common/model_integrity.py
RUOLO: Verifica unica degli artefatti del modello (SHA-256 dei file + firma Ed25519 del
manifest), usata da servizio ML, Model Repository e Training Zone.

Fail-closed: un file senza hash registrato, un hash diverso o una firma assente/non valida
fanno fallire la verifica. La firma si salta solo se il chiamante lo chiede esplicitamente
(require_signature=False), cosa che i servizi fanno solo in ambiente di test.
"""

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from cryptography.hazmat.primitives import serialization

from common.model_signing import verify_manifest_ed25519

PathLike = Union[str, Path]


class ModelIntegrityError(ValueError):
    """Artefatti del modello alterati, incompleti o non firmati."""


def sha256_file(path: PathLike) -> str:
    """SHA-256 di un file letto a blocchi da 64 KB."""
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def public_pem_from_private(private_pem: str) -> str:
    """Chiave pubblica Ed25519 (PEM) ricavata dalla privata: serve al trainer per verificare."""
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
    Verifica model.onnx (e model.onnx.data, se presente accanto) contro gli hash del manifest,
    poi la firma Ed25519 del manifest. Solleva ModelIntegrityError al primo problema.
    """
    onnx_path = Path(onnx_path)
    if not onnx_path.is_file():
        raise ModelIntegrityError(f"File del modello mancante: {onnx_path.name}.")

    integrity = metadata.get("artifacts_integrity") or {}
    expected_onnx = integrity.get("model.onnx", metadata.get("model_sha256", ""))
    if not expected_onnx:
        raise ModelIntegrityError("Nessun hash SHA-256 registrato per model.onnx.")
    if sha256_file(onnx_path).lower() != str(expected_onnx).lower():
        raise ModelIntegrityError("Hash SHA-256 non valido per model.onnx.")

    data_path = onnx_path.with_name(onnx_path.name + ".data")
    if data_path.is_file():
        expected_data = integrity.get("model.onnx.data", "")
        if not expected_data:
            raise ModelIntegrityError("model.onnx.data presente ma senza hash registrato.")
        if sha256_file(data_path).lower() != str(expected_data).lower():
            raise ModelIntegrityError("Hash SHA-256 non valido per model.onnx.data.")

    if not require_signature:
        return
    if not public_pem:
        raise ModelIntegrityError("Chiave pubblica di firma non configurata: verifica impossibile.")
    if not verify_manifest_ed25519(dict(metadata), public_pem):
        raise ModelIntegrityError("Firma Ed25519 del manifest non valida o assente.")


def verify_model_dir(
    model_dir: PathLike, public_pem: Optional[str], require_signature: bool = True
) -> Dict[str, Any]:
    """Legge model_metadata.json di una cartella, ne verifica gli artefatti e lo restituisce."""
    model_dir = Path(model_dir)
    meta_path = model_dir / "model_metadata.json"
    if not meta_path.is_file():
        raise ModelIntegrityError("model_metadata.json mancante.")
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ModelIntegrityError(f"model_metadata.json non leggibile: {exc}") from exc
    if not isinstance(metadata, dict):
        raise ModelIntegrityError("model_metadata.json non è un oggetto JSON.")
    verify_model_artifacts(model_dir / "model.onnx", metadata, public_pem, require_signature)
    return metadata
