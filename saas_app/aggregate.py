"""
FILE: saas_app/aggregate.py
RUOLO: Job di aggregazione (CronJob ogni 15 minuti): rigenera le viste aggregate del manager.

Gira con il ruolo saas_aggregator, che ha solo il privilegio MAINTAIN sulle viste: le
aggiorna senza leggerle e senza accedere alle tabelle operative.
"""

import logging
import sys

from saas_app import repositories as repo
from saas_app.config import saas_settings
from saas_app.db import SessionLocal

logging.basicConfig(
    level=getattr(logging, saas_settings.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("aggregation-job")


def main() -> int:
    saas_settings.validate_security_secrets(require_jwt=False)
    try:
        with SessionLocal() as db:
            repo.refresh_manager_views(db)
            db.commit()
    except Exception as exc:
        logger.error("Rigenerazione delle viste aggregate fallita: %s", exc)
        return 1
    logger.info("[✓] Viste aggregate del manager rigenerate (%s).", ", ".join(repo.MANAGER_VIEWS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
