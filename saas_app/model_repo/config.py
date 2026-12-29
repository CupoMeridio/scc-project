"""Model Repository configuration, read from the environment at startup.

storage and http read it as `config.NAME` at every use: tests replace it with
monkeypatch on this module.
"""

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
