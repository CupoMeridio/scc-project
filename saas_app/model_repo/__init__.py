"""Compatibilita pubblica del Model Repository."""

import os
from pathlib import Path

MODEL_REPO_DIR = Path(os.getenv("MODEL_REPO_DIR", "/var/lib/model-repo"))
BASELINE_MODEL_DIR = Path(os.getenv("BASELINE_MODEL_DIR", "/app/baseline_model"))
MODEL_REPO_UPLOAD_TOKEN = os.getenv("MODEL_REPO_UPLOAD_TOKEN", "")
MODEL_SIGNING_PUBLIC_KEY_PEM = os.getenv("MODEL_SIGNING_PUBLIC_KEY_PEM", "").replace("\\n", "\n")
SAAS_ENV = os.getenv("SAAS_ENV", "production").lower()
MODEL_REPO_MAX_VERSIONS = max(3, int(os.getenv("MODEL_REPO_MAX_VERSIONS", "10")))
ALLOWED_FILES = frozenset({"model.onnx", "model.onnx.data", "model_metadata.json"})
MAX_REPORTS = 52

from .cli import main
from .http import app, latest_reports, save_report
from .storage import (
    RepositoryError,
    _verify_dir_integrity,
    active_version,
    bootstrap_repository,
    list_versions,
    promote,
    read_history,
    rollback,
    stored_versions,
)

__all__ = [
    "RepositoryError", "active_version", "app", "bootstrap_repository",
    "latest_reports", "list_versions", "main", "promote", "read_history",
    "rollback", "save_report", "stored_versions", "_verify_dir_integrity",
]
