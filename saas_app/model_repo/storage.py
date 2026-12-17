"""Persistence and operations on the model repository."""

import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from common.model_integrity import sha256_file, verify_model_dir

from . import config

logger = logging.getLogger("saas-model-repo")

_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")

class RepositoryError(Exception):
    """Repository state error (missing version, conflict, invalid artifacts)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _versions_dir() -> Path:
    return config.MODEL_REPO_DIR / "versions"


def _active_file() -> Path:
    return config.MODEL_REPO_DIR / "active.json"


def _history_file() -> Path:
    return config.MODEL_REPO_DIR / "history.jsonl"


def _reports_dir() -> Path:
    return config.MODEL_REPO_DIR / "reports"


# Champion quality reports kept (one per week: about one year).
MAX_REPORTS = 52


def _signing_key() -> str:
    return config.MODEL_SIGNING_PUBLIC_KEY_PEM or os.getenv("MODEL_SIGNING_PUBLIC_KEY_PEM", "").replace("\\n", "\n")


def validate_version_name(version: object) -> str:
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise RepositoryError(f"Invalid version name: {version!r}")
    return version


def version_key(version: str) -> Tuple:
    """Numeric order on the first three components (1.0.10 > 1.0.9), then on the suffix."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", version)
    if not m:
        return (-1, -1, -1, version)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4))


def _version_dir(version: str) -> Path:
    return _versions_dir() / validate_version_name(version)


@contextmanager
def _repo_lock() -> Iterator[None]:
    """Serialise publication and rollback (uvicorn process and CLI in the same pod)."""
    config.MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    with open(config.MODEL_REPO_DIR / ".lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _verify_dir_integrity(model_dir: Path, require_signature: bool = False) -> Dict[str, object]:
    """
    SHA-256 hashes of the artifacts and, when requested, Ed25519 signature of the manifest
    (common/model_integrity.py). The signature is required for publication and for putting a version in service;
    the image baseline at first startup may be unsigned (the deploy signs it).
    Without a public key the verification fails, except in tests without a key.
    """
    pub_pem = _signing_key()
    check_signature = require_signature and (bool(pub_pem) or config.SAAS_ENV != "test")
    return verify_model_dir(model_dir, pub_pem, require_signature=check_signature)


def _read_active() -> Dict[str, object]:
    path = _active_file()
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def active_version() -> Optional[str]:
    version = _read_active().get("model_version")
    return str(version) if version else None


def _write_active(version: str, previous: Optional[str], reason: str) -> None:
    """Move the pointer to the served version with a single atomic rename."""
    payload = {
        "model_version": version,
        "previous_version": previous,
        "activated_at": _now(),
        "reason": reason,
    }
    fd, tmp = tempfile.mkstemp(prefix=".active_", dir=str(config.MODEL_REPO_DIR))
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(tmp, _active_file())


def _append_history(action: str, **fields: object) -> None:
    entry = {"at": _now(), "action": action, **fields}
    with _history_file().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def read_history() -> List[Dict[str, object]]:
    path = _history_file()
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _active_dir() -> Path:
    version = active_version()
    if not version:
        raise RepositoryError("No active version in the repository.")
    return _version_dir(version)


def stored_versions() -> List[str]:
    root = _versions_dir()
    if not root.is_dir():
        return []
    return sorted(
        (d.name for d in root.iterdir() if d.is_dir() and _VERSION_RE.match(d.name)),
        key=version_key,
    )


def _baseline_version() -> Optional[str]:
    for entry in read_history():
        if entry.get("action") == "bootstrap":
            return str(entry.get("model_version"))
    return None


def _prune_old_versions() -> None:
    """Keep at most config.MODEL_REPO_MAX_VERSIONS versions, removing the oldest published ones."""
    active = _read_active()
    stored_now = stored_versions()
    # Besides the active, previous and baseline versions, the most recent one is kept: it is the one
    # waiting for the administrator's decision.
    latest = max(stored_now, key=version_key) if stored_now else None
    keep = {active.get("model_version"), active.get("previous_version"), _baseline_version(), latest}
    order = [str(e["model_version"]) for e in read_history() if e.get("action") in ("bootstrap", "publish")]
    stored = set(stored_versions())
    excess = len(stored) - config.MODEL_REPO_MAX_VERSIONS
    for version in order:
        if excess <= 0:
            break
        if version in stored and version not in keep:
            shutil.rmtree(_version_dir(version), ignore_errors=True)
            stored.discard(version)
            excess -= 1
            _append_history("prune", model_version=version)
            logger.info("Version %s removed by the retention limit.", version)


def _install_version(staging: Path, version: str) -> None:
    _versions_dir().mkdir(parents=True, exist_ok=True)
    staging.rename(_version_dir(version))


def bootstrap_repository() -> None:
    config.MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    with _repo_lock():
        version = active_version()
        if version and (_versions_dir() / version).is_dir():
            _verify_dir_integrity(_version_dir(version))
            return

        # First startup on an empty PVC: the image baseline becomes the first version.
        if not config.BASELINE_MODEL_DIR.is_dir():
            raise RuntimeError(f"Baseline directory not found: {config.BASELINE_MODEL_DIR}")
        staging = Path(tempfile.mkdtemp(prefix=".bootstrap_", dir=str(config.MODEL_REPO_DIR)))
        try:
            for fname in config.ALLOWED_FILES:
                src = config.BASELINE_MODEL_DIR / fname
                if src.is_file():
                    shutil.copy2(src, staging / fname)
            meta = _verify_dir_integrity(staging)
            version = validate_version_name(str(meta.get("model_version", "")))
            if (_versions_dir() / version).is_dir():
                shutil.rmtree(staging)
                _verify_dir_integrity(_version_dir(version))
            else:
                _install_version(staging, version)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        _write_active(version, None, "bootstrap")
        _append_history("bootstrap", model_version=version, model_sha256=meta.get("model_sha256"))
        logger.info("[✓] Model Repository initialised with baseline %s.", version)


def _artifact_hashes(model_dir: Path) -> Dict[str, str]:
    return {f: sha256_file(model_dir / f) for f in ("model.onnx", "model.onnx.data") if (model_dir / f).is_file()}


def publish_from_dir(staging: Path) -> Tuple[str, str]:
    """
    Register the artifacts already verified in `staging` as a new version, without putting it
    in service: the active version changes only with `promote` (administrator action).

    Returns (version, outcome). An existing version is not overwritten (409), with
    one exception: if the weights are identical only the manifest is updated (new signature of the
    same baseline at deploy).
    """
    meta = _verify_dir_integrity(staging, require_signature=True)
    version = validate_version_name(str(meta.get("model_version", "")))
    with _repo_lock():
        target = _versions_dir() / version
        if target.is_dir():
            if _artifact_hashes(target) != _artifact_hashes(staging):
                raise RepositoryError(
                    f"Version {version} already exists with different weights: published versions are immutable."
                )
            os.replace(staging / "model_metadata.json", target / "model_metadata.json")
            shutil.rmtree(staging, ignore_errors=True)
            _append_history("resign", model_version=version, model_sha256=meta.get("model_sha256"))
            logger.info("[✓] Manifest of version %s updated (same weights).", version)
            return version, "resigned"

        _install_version(staging, version)
        _append_history("publish", model_version=version, active_version=active_version(),
                        model_sha256=meta.get("model_sha256"))
        _prune_old_versions()
    logger.info("[✓] Published version %s, awaiting promotion (in service: %s).",
                version, active_version())
    return version, "published"


def gate_status(meta: Dict[str, object]) -> str:
    """Champion/Challenger gate outcome written (and signed) by retraining: passed, failed or none."""
    gate = meta.get("promotion_gate")
    if not isinstance(gate, dict):
        return "none"
    return "passed" if gate.get("passed") is True else "failed"


def _activate(target: str, action: str, **history_fields: object) -> Tuple[str, str]:
    """
    Put a stored version in service, after re-verifying hashes and signature: a
    version tampered with on the PVC never goes into service. Returns (previous version, new one).
    """
    current = _read_active().get("model_version")
    target = validate_version_name(str(target))
    if target == current:
        raise RepositoryError(f"Version {target} is already active.")
    if not (_versions_dir() / target).is_dir():
        raise RepositoryError(f"Version {target} not present in the repository.")
    try:
        meta = _verify_dir_integrity(_version_dir(target), require_signature=True)
    except ValueError as exc:
        raise RepositoryError(f"Version {target} cannot be activated: {exc}") from exc
    if action == "promote":
        status_ = gate_status(meta)
        if status_ != "passed" and not history_fields.get("forced"):
            raise RepositoryError(
                f"Version {target} did not pass the Champion/Challenger gate (outcome: {status_}): "
                "to promote it anyway use --force and --reason \"reason\"."
            )
        history_fields["gate"] = status_
    _write_active(target, str(current) if current else None, action)
    _append_history(action, model_version=target, previous_version=current, **history_fields)
    return str(current), target


def promote(
    to_version: Optional[str] = None,
    force: bool = False,
    reason: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Administrator action: put a published version in service (by default the
    most recent, i.e. the one just proposed by retraining). Returns (previous, promoted).

    A version that did not pass the gate (or without an outcome, fail-closed) is promoted only
    with `force` and a reason, which stay in the log.
    """
    reason = (reason or "").strip()
    if force and len(reason) < 10:
        raise RepositoryError("A forced promotion requires a reason (--reason, at least 10 characters).")
    with _repo_lock():
        target = to_version
        if not target:
            stored = stored_versions()
            target = max(stored, key=version_key) if stored else None
        if not target:
            raise RepositoryError("No version in the repository.")
        extra: Dict[str, object] = {"forced": True, "reason": reason} if force else {}
        previous, promoted = _activate(str(target), "promote", **extra)
    logger.warning("[PROMOTION%s] Active version: %s (was %s).", " FORCED" if force else "", promoted, previous)
    return previous, promoted


def rollback(to_version: Optional[str] = None) -> Tuple[str, str]:
    """
    Reactivate a stored version (by default the one active before the current one).
    Returns (previous version, restored version).
    """
    with _repo_lock():
        target = to_version or _read_active().get("previous_version")
        if not target:
            raise RepositoryError("No previous version to restore: pass --to <version>.")
        previous, restored = _activate(str(target), "rollback")
    logger.warning("[ROLLBACK] Active version: %s (was %s).", restored, previous)
    return previous, restored


def list_versions() -> List[Dict[str, object]]:
    active = active_version()
    stored = stored_versions()
    latest = max(stored, key=version_key) if stored else None
    # Pending: the most recent one, if it is newer than the one in service and was never active.
    ever_active = {str(e.get("model_version")) for e in read_history()
                   if e.get("action") in ("bootstrap", "promote", "rollback")}
    pending = (
        latest if latest and active and latest not in ever_active
        and version_key(latest) > version_key(active) else None
    )
    out: List[Dict[str, object]] = []
    for version in stored:
        try:
            meta = json.loads((_version_dir(version) / "model_metadata.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        out.append({
            "model_version": version,
            "active": version == active,
            "pending": version == pending,
            "created_at": meta.get("created_at"),
            "trained_until": meta.get("trained_until"),
            "model_sha256": meta.get("model_sha256"),
            "signed": bool(meta.get("manifest_signature")),
            "gate": gate_status(meta),
        })
    return out


