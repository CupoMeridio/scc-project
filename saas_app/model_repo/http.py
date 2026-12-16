"""Interfaccia FastAPI del Model Repository."""

import base64
import json
import logging
import os
import secrets
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

import saas_app.model_repo as config
from common.model_integrity import ModelIntegrityError

from .storage import (
    RepositoryError,
    _active_dir,
    _repo_lock,
    _reports_dir,
    _signing_key,
    _verify_dir_integrity,
    _version_dir,
    active_version,
    bootstrap_repository,
    list_versions,
    publish_from_dir,
    stored_versions,
    validate_version_name,
    version_key,
)

logger = logging.getLogger("saas-model-repo")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if config.SAAS_ENV != "test" and len(config.MODEL_REPO_UPLOAD_TOKEN) < 32:
        raise RuntimeError("[FAIL-CLOSED] config.MODEL_REPO_UPLOAD_TOKEN mancante o inferiore a 32 caratteri.")
    if config.SAAS_ENV != "test" and "BEGIN PUBLIC KEY" not in _signing_key():
        raise RuntimeError("[FAIL-CLOSED] config.MODEL_SIGNING_PUBLIC_KEY_PEM mancante: firme dei modelli non verificabili.")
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
    if filename not in config.ALLOWED_FILES:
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
        for old in sorted(reports.glob("*.json"))[:-config.MAX_REPORTS]:
            old.unlink(missing_ok=True)
    if report.status == "alert":
        logger.warning("[QUALITÀ CHAMPION] Alert per la versione %s: %s",
                       report.champion_version, "; ".join(report.reasons))
    return name


def latest_reports(limit: int = 1) -> List[dict]:
    files = sorted(_reports_dir().glob("*.json"))[-limit:] if _reports_dir().is_dir() else []
    return [json.loads(f.read_text(encoding="utf-8")) for f in reversed(files)]


def _require_upload_token(x_repo_token: Optional[str]) -> None:
    """Solo il trainer scrive nel repository (versioni e report), con il token di upload."""
    expected_token = config.MODEL_REPO_UPLOAD_TOKEN or os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
    if not expected_token or not x_repo_token or not secrets.compare_digest(x_repo_token, expected_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token upload non valido.")


@app.put("/reports")
def put_report(report: QualityReport, x_repo_token: Optional[str] = Header(default=None)) -> dict:
    """Il trainer salva il report del giro (stesso token della pubblicazione)."""
    _require_upload_token(x_repo_token)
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
    _require_upload_token(x_repo_token)

    try:
        meta_bytes = base64.b64decode(bundle.metadata_b64, validate=True)
        onnx_bytes = base64.b64decode(bundle.onnx_b64, validate=True)
        data_bytes = base64.b64decode(bundle.data_b64, validate=True) if bundle.data_b64 else None
        meta = json.loads(meta_bytes.decode("utf-8"))
        validate_version_name(meta.get("model_version"))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    config.MODEL_REPO_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".publish_", dir=str(config.MODEL_REPO_DIR)))
    try:
        (staging / "model_metadata.json").write_bytes(meta_bytes)
        (staging / "model.onnx").write_bytes(onnx_bytes)
        if data_bytes is not None:
            (staging / "model.onnx.data").write_bytes(data_bytes)
        # Hash e firma si verificano una volta sola, sui file scritti (publish_from_dir).
        version, outcome = publish_from_dir(staging)
    except ModelIntegrityError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except RepositoryError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc

    return {"status": outcome, "model_version": version, "active_version": active_version()}


