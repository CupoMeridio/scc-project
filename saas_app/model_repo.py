"""
FILE: saas_app/model_repo.py
RUOLO: Servizio Data Zone "Model Repository" (attach/arch.pdf).

Conserva le versioni validate del modello con i loro checksum (part3, tabella dei
componenti) e permette di ripristinare una versione precedente (cloud_mechanisms,
"a previous version can be restored").

Layout su PVC:
    versions/<model_version>/   artefatti ONNX + metadati, immutabili dopo la pubblicazione
    active.json                 versione servita ai pod di predizione (cambio atomico)
    history.jsonl               registro di bootstrap, pubblicazioni, promozioni, nuove firme e rollback

Pubblicare e mettere in servizio sono due passi separati:
- PUT /models/publish (autenticato, solo dal CronJob della Training Zone) conserva una nuova
  versione, che resta in attesa: la versione servita ai pod non cambia;
- promozione e rollback sono azioni dell'amministratore da riga di comando dentro il pod
  (`kubectl exec`, vedi `make model-promote` e `make model-rollback`), non esposte via HTTP.
  Così una Training Zone compromessa può al massimo pubblicare una versione firmata, ma non
  metterla in servizio.

Interfacce HTTP in sola lettura per i pod di predizione e il retraining (manifest, artefatti,
elenco versioni).
"""

import argparse
import base64
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Literal, Optional, Tuple

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from common.model_integrity import ModelIntegrityError, sha256_file, verify_model_dir

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("saas-model-repo")

MODEL_REPO_DIR = Path(os.getenv("MODEL_REPO_DIR", "/var/lib/model-repo"))
BASELINE_MODEL_DIR = Path(os.getenv("BASELINE_MODEL_DIR", "/app/baseline_model"))
MODEL_REPO_UPLOAD_TOKEN = os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
MODEL_SIGNING_PUBLIC_KEY_PEM = os.getenv("MODEL_SIGNING_PUBLIC_KEY_PEM", "").replace("\\n", "\n")
SAAS_ENV = os.getenv("SAAS_ENV", "production").lower()
# Versioni conservate sul PVC. La versione attiva, la precedente e la baseline non vengono mai rimosse.
MODEL_REPO_MAX_VERSIONS = max(3, int(os.getenv("MODEL_REPO_MAX_VERSIONS", "10")))

ALLOWED_FILES = frozenset({"model.onnx", "model.onnx.data", "model_metadata.json"})
# La versione diventa un nome di directory: niente separatori di percorso né nomi speciali.
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")


class RepositoryError(Exception):
    """Errore di stato del repository (versione assente, conflitto, artefatti non validi)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _versions_dir() -> Path:
    return MODEL_REPO_DIR / "versions"


def _active_file() -> Path:
    return MODEL_REPO_DIR / "active.json"


def _history_file() -> Path:
    return MODEL_REPO_DIR / "history.jsonl"


def _reports_dir() -> Path:
    return MODEL_REPO_DIR / "reports"


# Report dei controlli di qualità del Champion conservati (uno a settimana: circa un anno).
MAX_REPORTS = 52


def _signing_key() -> str:
    return MODEL_SIGNING_PUBLIC_KEY_PEM or os.getenv("MODEL_SIGNING_PUBLIC_KEY_PEM", "").replace("\\n", "\n")


def validate_version_name(version: object) -> str:
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise RepositoryError(f"Nome di versione non valido: {version!r}")
    return version


def version_key(version: str) -> Tuple:
    """Ordine numerico sulle prime tre componenti (1.0.10 > 1.0.9), poi sul suffisso."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", version)
    if not m:
        return (-1, -1, -1, version)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4))


def _version_dir(version: str) -> Path:
    return _versions_dir() / validate_version_name(version)


@contextmanager
def _repo_lock() -> Iterator[None]:
    """Serializza pubblicazione e rollback (processo uvicorn e CLI dentro lo stesso pod)."""
    MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    with open(MODEL_REPO_DIR / ".lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _verify_dir_integrity(model_dir: Path, require_signature: bool = False) -> Dict[str, object]:
    """
    Hash SHA-256 degli artefatti e, se richiesto, firma Ed25519 del manifest
    (common/model_integrity.py). La firma si richiede per pubblicazione e messa in servizio;
    la baseline dell'immagine al primo avvio può non essere firmata (la firma il deploy).
    Senza chiave pubblica la verifica fallisce, salvo che nei test senza chiave.
    """
    pub_pem = _signing_key()
    check_signature = require_signature and (bool(pub_pem) or SAAS_ENV != "test")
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
    """Sposta il puntatore alla versione servita con una sola rinomina atomica."""
    payload = {
        "model_version": version,
        "previous_version": previous,
        "activated_at": _now(),
        "reason": reason,
    }
    fd, tmp = tempfile.mkstemp(prefix=".active_", dir=str(MODEL_REPO_DIR))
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
        raise RepositoryError("Nessuna versione attiva nel repository.")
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
    """Mantiene al massimo MODEL_REPO_MAX_VERSIONS versioni, rimuovendo le più vecchie pubblicate."""
    active = _read_active()
    stored_now = stored_versions()
    # Oltre ad attiva, precedente e baseline si conserva la più recente: è quella in attesa
    # della decisione dell'amministratore.
    latest = max(stored_now, key=version_key) if stored_now else None
    keep = {active.get("model_version"), active.get("previous_version"), _baseline_version(), latest}
    order = [str(e["model_version"]) for e in read_history() if e.get("action") in ("bootstrap", "publish")]
    stored = set(stored_versions())
    excess = len(stored) - MODEL_REPO_MAX_VERSIONS
    for version in order:
        if excess <= 0:
            break
        if version in stored and version not in keep:
            shutil.rmtree(_version_dir(version), ignore_errors=True)
            stored.discard(version)
            excess -= 1
            _append_history("prune", model_version=version)
            logger.info("Versione %s rimossa per limite di conservazione.", version)


def _install_version(staging: Path, version: str) -> None:
    _versions_dir().mkdir(parents=True, exist_ok=True)
    staging.rename(_version_dir(version))


def bootstrap_repository() -> None:
    MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    with _repo_lock():
        version = active_version()
        if version and (_versions_dir() / version).is_dir():
            _verify_dir_integrity(_version_dir(version))
            return

        # Primo avvio su PVC vuoto: la baseline dell'immagine diventa la prima versione.
        if not BASELINE_MODEL_DIR.is_dir():
            raise RuntimeError(f"Directory baseline non trovata: {BASELINE_MODEL_DIR}")
        staging = Path(tempfile.mkdtemp(prefix=".bootstrap_", dir=str(MODEL_REPO_DIR)))
        try:
            for fname in ALLOWED_FILES:
                src = BASELINE_MODEL_DIR / fname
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
        logger.info("[✓] Model Repository inizializzato con la baseline %s.", version)


def _artifact_hashes(model_dir: Path) -> Dict[str, str]:
    return {f: sha256_file(model_dir / f) for f in ("model.onnx", "model.onnx.data") if (model_dir / f).is_file()}


def publish_from_dir(staging: Path) -> Tuple[str, str]:
    """
    Registra gli artefatti già verificati in `staging` come nuova versione, senza metterla
    in servizio: la versione attiva cambia solo con `promote` (azione dell'amministratore).

    Ritorna (versione, esito). Una versione esistente non viene sovrascritta (409), con
    un'eccezione: se i pesi sono identici si aggiorna solo il manifest (nuova firma della
    stessa baseline al deploy).
    """
    meta = _verify_dir_integrity(staging, require_signature=True)
    version = validate_version_name(str(meta.get("model_version", "")))
    with _repo_lock():
        target = _versions_dir() / version
        if target.is_dir():
            if _artifact_hashes(target) != _artifact_hashes(staging):
                raise RepositoryError(
                    f"La versione {version} esiste già con pesi diversi: le versioni pubblicate sono immutabili."
                )
            os.replace(staging / "model_metadata.json", target / "model_metadata.json")
            shutil.rmtree(staging, ignore_errors=True)
            _append_history("resign", model_version=version, model_sha256=meta.get("model_sha256"))
            logger.info("[✓] Manifest della versione %s aggiornato (stessi pesi).", version)
            return version, "resigned"

        _install_version(staging, version)
        _append_history("publish", model_version=version, active_version=active_version(),
                        model_sha256=meta.get("model_sha256"))
        _prune_old_versions()
    logger.info("[✓] Pubblicata la versione %s, in attesa di promozione (in servizio: %s).",
                version, active_version())
    return version, "published"


def gate_status(meta: Dict[str, object]) -> str:
    """Esito del gate Champion/Challenger scritto (e firmato) dal retraining: passed, failed o none."""
    gate = meta.get("promotion_gate")
    if not isinstance(gate, dict):
        return "none"
    return "passed" if gate.get("passed") is True else "failed"


def _activate(target: str, action: str, **history_fields: object) -> Tuple[str, str]:
    """
    Mette in servizio una versione conservata, dopo aver riverificato hash e firma: una
    versione alterata sul PVC non entra mai in servizio. Ritorna (versione precedente, nuova).
    """
    current = _read_active().get("model_version")
    target = validate_version_name(str(target))
    if target == current:
        raise RepositoryError(f"La versione {target} è già attiva.")
    if not (_versions_dir() / target).is_dir():
        raise RepositoryError(f"Versione {target} non presente nel repository.")
    try:
        meta = _verify_dir_integrity(_version_dir(target), require_signature=True)
    except ValueError as exc:
        raise RepositoryError(f"Versione {target} non attivabile: {exc}") from exc
    if action == "promote":
        status_ = gate_status(meta)
        if status_ != "passed" and not history_fields.get("forced"):
            raise RepositoryError(
                f"La versione {target} non ha superato il gate Champion/Challenger (esito: {status_}): "
                "per promuoverla comunque servono --force e --reason \"motivazione\"."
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
    Azione dell'amministratore: mette in servizio una versione pubblicata (per default la
    più recente, cioè quella appena proposta dal retraining). Ritorna (precedente, promossa).

    Una versione che non ha superato il gate (o senza esito, fail-closed) si promuove solo
    con `force` e una motivazione, che restano nel registro.
    """
    reason = (reason or "").strip()
    if force and len(reason) < 10:
        raise RepositoryError("Una promozione forzata richiede una motivazione (--reason, almeno 10 caratteri).")
    with _repo_lock():
        target = to_version
        if not target:
            stored = stored_versions()
            target = max(stored, key=version_key) if stored else None
        if not target:
            raise RepositoryError("Nessuna versione nel repository.")
        extra: Dict[str, object] = {"forced": True, "reason": reason} if force else {}
        previous, promoted = _activate(str(target), "promote", **extra)
    logger.warning("[PROMOZIONE%s] Versione attiva: %s (era %s).", " FORZATA" if force else "", promoted, previous)
    return previous, promoted


def rollback(to_version: Optional[str] = None) -> Tuple[str, str]:
    """
    Riattiva una versione conservata (per default quella attiva prima dell'attuale).
    Ritorna (versione precedente, versione ripristinata).
    """
    with _repo_lock():
        target = to_version or _read_active().get("previous_version")
        if not target:
            raise RepositoryError("Nessuna versione precedente da ripristinare: indicare --to <versione>.")
        previous, restored = _activate(str(target), "rollback")
    logger.warning("[ROLLBACK] Versione attiva: %s (era %s).", restored, previous)
    return previous, restored


def list_versions() -> List[Dict[str, object]]:
    active = active_version()
    stored = stored_versions()
    latest = max(stored, key=version_key) if stored else None
    # In attesa: la più recente, se è più nuova di quella in servizio e non è mai stata attiva.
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if SAAS_ENV != "test" and len(MODEL_REPO_UPLOAD_TOKEN) < 32:
        raise RuntimeError("[FAIL-CLOSED] MODEL_REPO_UPLOAD_TOKEN mancante o inferiore a 32 caratteri.")
    if SAAS_ENV != "test" and "BEGIN PUBLIC KEY" not in _signing_key():
        raise RuntimeError("[FAIL-CLOSED] MODEL_SIGNING_PUBLIC_KEY_PEM mancante: firme dei modelli non verificabili.")
    bootstrap_repository()
    yield


app = FastAPI(
    title="Diabetes Model Repository",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    return {"status": "healthy", "service": "model-repository"}


@app.get("/ready")
def ready() -> dict:
    try:
        meta = _verify_dir_integrity(_active_dir())
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Repository non pronto: {exc}",
        ) from exc
    return {
        "status": "ready",
        "model_version": meta.get("model_version", "unknown"),
    }


def _manifest_for(model_dir: Path) -> dict:
    try:
        meta = _verify_dir_integrity(model_dir)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Artefatti del repository non validi: {exc}",
        ) from exc
    files: List[str] = [f for f in ("model_metadata.json", "model.onnx", "model.onnx.data") if (model_dir / f).is_file()]
    versions = stored_versions()
    return {
        "model_version": meta.get("model_version", "unknown"),
        "artifacts_integrity": meta.get("artifacts_integrity", {}),
        "files": files,
        # Versione più alta mai conservata: il retraining numera il Challenger a partire da
        # questa, così dopo un rollback non riusa il numero di una versione già pubblicata.
        "latest_version": max(versions, key=version_key) if versions else None,
    }


def _resolve_version_dir(version: str) -> Path:
    try:
        model_dir = _version_dir(version)
    except RepositoryError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versione non trovata.") from exc
    if not model_dir.is_dir():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Versione non trovata.")
    return model_dir


def _artifact_response(model_dir: Path, filename: str) -> FileResponse:
    if filename not in ALLOWED_FILES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artefatto non trovato.")
    target = model_dir / filename
    if not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artefatto non presente.")
    media_type = "application/json" if filename.endswith(".json") else "application/octet-stream"
    return FileResponse(path=str(target), media_type=media_type, filename=filename)


@app.get("/models/current/manifest")
def get_manifest() -> dict:
    try:
        model_dir = _active_dir()
    except RepositoryError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return _manifest_for(model_dir)


@app.get("/models/current/{filename}")
def download_artifact(filename: str):
    try:
        model_dir = _active_dir()
    except RepositoryError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return _artifact_response(model_dir, filename)


@app.get("/models/versions")
def get_versions() -> dict:
    return {"active_version": active_version(), "versions": list_versions()}


@app.get("/models/versions/{version}/manifest")
def get_version_manifest(version: str) -> dict:
    return _manifest_for(_resolve_version_dir(version))


@app.get("/models/versions/{version}/{filename}")
def download_version_artifact(version: str, filename: str):
    # I pod scaricano per versione esplicita: un rollback o una pubblicazione a metà
    # download non può mescolare file di versioni diverse.
    return _artifact_response(_resolve_version_dir(version), filename)


class QualityReport(BaseModel):
    """Report del controllo settimanale del Champion (solo metriche, nessun dato sanitario)."""

    model_config = ConfigDict(extra="allow")

    type: Literal["champion_quality"]
    run_at: datetime
    champion_version: str
    status: Literal["ok", "alert", "insufficient_data"]
    n_forecasts: int
    reasons: List[str] = []
    retrain_outcome: Optional[str] = None


def save_report(report: QualityReport) -> str:
    reports = _reports_dir()
    reports.mkdir(parents=True, exist_ok=True)
    name = report.run_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".json"
    with _repo_lock():
        (reports / name).write_text(report.model_dump_json(indent=2), encoding="utf-8")
        for old in sorted(reports.glob("*.json"))[:-MAX_REPORTS]:
            old.unlink(missing_ok=True)
    if report.status == "alert":
        logger.warning("[QUALITÀ CHAMPION] Alert per la versione %s: %s",
                       report.champion_version, "; ".join(report.reasons))
    return name


def latest_reports(limit: int = 1) -> List[dict]:
    files = sorted(_reports_dir().glob("*.json"))[-limit:] if _reports_dir().is_dir() else []
    return [json.loads(f.read_text(encoding="utf-8")) for f in reversed(files)]


@app.put("/reports")
def put_report(report: QualityReport, x_repo_token: Optional[str] = Header(default=None)) -> dict:
    """Il trainer salva il report del giro (stesso token della pubblicazione)."""
    expected_token = MODEL_REPO_UPLOAD_TOKEN or os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
    if not expected_token or not x_repo_token or not secrets.compare_digest(x_repo_token, expected_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token upload non valido.")
    return {"status": "stored", "report": save_report(report)}


@app.get("/reports/latest")
def get_latest_report() -> dict:
    """Stato dell'ultimo controllo di qualità, letto dall'SLA monitor."""
    found = latest_reports(1)
    if not found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nessun report disponibile.")
    return found[0]


class PublishBundle(BaseModel):
    metadata_b64: str
    onnx_b64: str
    data_b64: Optional[str] = None


@app.put("/models/publish")
def publish_model(
    bundle: PublishBundle,
    x_repo_token: Optional[str] = Header(default=None),
) -> dict:
    expected_token = MODEL_REPO_UPLOAD_TOKEN or os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
    if not expected_token or not x_repo_token or not secrets.compare_digest(x_repo_token, expected_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token upload non valido.")

    try:
        meta_bytes = base64.b64decode(bundle.metadata_b64, validate=True)
        onnx_bytes = base64.b64decode(bundle.onnx_b64, validate=True)
        data_bytes = base64.b64decode(bundle.data_b64, validate=True) if bundle.data_b64 else None
        meta = json.loads(meta_bytes.decode("utf-8"))
        validate_version_name(meta.get("model_version"))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".publish_", dir=str(MODEL_REPO_DIR)))
    try:
        (staging / "model_metadata.json").write_bytes(meta_bytes)
        (staging / "model.onnx").write_bytes(onnx_bytes)
        if data_bytes is not None:
            (staging / "model.onnx.data").write_bytes(data_bytes)
        # Hash e firma si verificano una volta sola, sui file scritti (publish_from_dir).
        version, outcome = publish_from_dir(staging)
    except ModelIntegrityError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except RepositoryError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc

    return {"status": outcome, "model_version": version, "active_version": active_version()}


def main(argv: Optional[List[str]] = None) -> int:
    """
    CLI dell'amministratore: `python -m saas_app.model_repo versions|history|show [X]|rollback [--to X]`
    e `promote [--to X] [--force --reason "..."]`.
    """
    parser = argparse.ArgumentParser(description="Model Repository: versioni, promozione e rollback.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("versions", help="Elenca le versioni conservate e quella attiva.")
    sub.add_parser("history", help="Mostra il registro di pubblicazioni, promozioni e rollback.")
    rp = sub.add_parser("reports", help="Mostra gli ultimi report di qualità del Champion.")
    rp.add_argument("--last", type=int, default=5, help="Quanti report mostrare (default 5).")
    pr = sub.add_parser("promote", help="Mette in servizio una versione pubblicata.")
    pr.add_argument("--to", dest="to_version", default=None,
                    help="Versione da mettere in servizio (default: la più recente).")
    pr.add_argument("--force", action="store_true",
                    help="Promuove anche una versione che non ha superato il gate (richiede --reason).")
    pr.add_argument("--reason", default=None, help="Motivazione della promozione forzata (resta nel registro).")
    sv = sub.add_parser("show", help="Mostra metriche ed esito del gate di una versione.")
    sv.add_argument("version", nargs="?", default=None, help="Versione (default: la più recente).")
    rb = sub.add_parser("rollback", help="Riattiva una versione precedente.")
    rb.add_argument("--to", dest="to_version", default=None,
                    help="Versione da riattivare (default: quella attiva prima dell'attuale).")
    args = parser.parse_args(argv)

    if args.command == "versions":
        print("* in servizio   ? in attesa di promozione")
        for v in list_versions():
            mark = "*" if v["active"] else ("?" if v["pending"] else " ")
            signed = "firmata" if v["signed"] else "NON firmata"
            gate = {"passed": "gate superato", "failed": "gate NON superato", "none": "-"}[str(v["gate"])]
            print(f"{mark} {v['model_version']:<20} {signed:<12} {gate:<18} creata {v['created_at']}  sha256 {v['model_sha256']}")
        return 0
    if args.command == "reports":
        for report in latest_reports(max(1, args.last)):
            print(json.dumps(report, ensure_ascii=False))
        return 0
    if args.command == "history":
        for entry in read_history():
            print(json.dumps(entry, ensure_ascii=False))
        return 0
    if args.command == "show":
        stored = stored_versions()
        version = args.version or (max(stored, key=version_key) if stored else None)
        try:
            meta = json.loads((_version_dir(str(version)) / "model_metadata.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, RepositoryError):
            print(f"[ERRORE] Versione {version} non presente.", file=sys.stderr)
            return 1
        print(json.dumps({
            "model_version": meta.get("model_version"),
            "created_at": meta.get("created_at"),
            "trained_until": meta.get("trained_until"),
            "test_metrics": meta.get("test_metrics"),
            "promotion_gate": meta.get("promotion_gate"),
        }, indent=2, ensure_ascii=False))
        return 0
    try:
        if args.command == "promote":
            previous, current = promote(args.to_version, force=args.force, reason=args.reason)
        else:
            previous, current = rollback(args.to_version)
    except RepositoryError as exc:
        print(f"[ERRORE] {exc}", file=sys.stderr)
        return 1
    label = "Promozione eseguita" if args.command == "promote" else "Rollback eseguito"
    print(f"[✓] {label}: {previous} -> {current}. Riavviare i pod di predizione per caricarla.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
