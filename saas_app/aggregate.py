"""
FILE: saas_app/aggregate.py
PURPOSE: Aggregation job (CronJob every 15 minutes): refreshes the manager's aggregate views.

It runs with the saas_aggregator role, which has only the MAINTAIN privilege on the views: it
refreshes them without reading them and without accessing the operational tables.
"""

import logging
import sys

from saas_app import repositories as repo
from saas_app.config import configure_logging, saas_settings
from saas_app.db import SessionLocal

logger = logging.getLogger("aggregation-job")


def main() -> int:
    configure_logging()
    saas_settings.validate_security_secrets(require_jwt=False)
    try:
        with SessionLocal() as db:
            repo.refresh_manager_views(db)
            db.commit()
    except Exception as exc:
        logger.error("Refreshing the aggregate views failed: %s", exc)
        return 1
    logger.info("[✓] Manager aggregate views refreshed (%s).", ", ".join(repo.MANAGER_VIEWS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
