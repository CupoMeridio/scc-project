"""Model Repository: immutable model versions, promotion, rollback and quality reports.

storage (versions on disk), http (FastAPI API) and cli (administrator commands);
the configuration is in config.
"""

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
