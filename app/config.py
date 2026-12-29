"""
FILE: app/config.py
PURPOSE: Central handling of the application's configuration variables.
"""

import os  # Standard Python module for interacting with the operating system


class Settings:
    """
    Singleton class holding all of the application's configuration.

    TWELVE-FACTOR APP METHODOLOGY (Factor III: Config):
    Configuration parameters must never be hardcoded in the code.
    os.getenv(VARIABLE_NAME, DEFAULT_VALUE) is used so that:
    - if the environment variable exists (e.g. injected by Kubernetes from the YAML manifest),
      the process uses that value;
    - if it does not exist (local run), the given fallback value is used.
    """

    # Application name and version shown in the interactive Swagger (OpenAPI) interface
    PROJECT_NAME: str = "OhioT1DM Glucose Forecasting & Risk Classification API"
    VERSION: str = "1.0.0"

    # Path of the ONNX model file.
    # Default: "model/model.onnx" (a relative path that works both locally from the project root
    # and in the Docker container, whose WORKDIR is /app).
    # The model.onnx.data file (external weights) must sit in the same folder.
    MODEL_PATH: str = os.getenv("MODEL_PATH", "model/model.onnx")

    # Path of the JSON file holding the metadata (version, SHA256 hashes, normalisation parameters).
    METADATA_PATH: str = os.getenv("METADATA_PATH", "model/model_metadata.json")

    # Data Zone Model Repository (optional locally and in tests, mandatory on Kubernetes):
    # when set, the ML pods download the active Champion version into MODEL_CACHE_DIR at startup
    # and verify its SHA-256 integrity (strictly fail-closed).
    MODEL_REPO_URL: str = os.getenv("MODEL_REPO_URL", "")
    MODEL_CACHE_DIR: str = os.getenv("MODEL_CACHE_DIR", "/tmp/active_model")  # nosec B108 - /tmp is an emptyDir under readOnlyRootFilesystem
    MODEL_CA_CERT_PATH: str = os.getenv("MODEL_CA_CERT_PATH", "")
    MODEL_SIGNING_PUBLIC_KEY_PEM: str = os.getenv("MODEL_SIGNING_PUBLIC_KEY_PEM", "").replace("\\n", "\n")

    # NOTE: there is no "mock" mode. The application serves only the real ONNX model:
    # if the artifact or the normalisation parameters are missing, /ready and /predict answer 503.

    # Severity level of the system logs: "INFO", "WARNING", "ERROR", "DEBUG".
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    # Runtime environment: "production" hides the OpenAPI documentation.
    ML_ENV: str = os.getenv("ML_ENV", "production").lower()


# Global instance importable by every module of the project (e.g. from app.config import settings)
settings = Settings()
