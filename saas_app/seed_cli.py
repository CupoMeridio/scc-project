"""
FILE: saas_app/seed_cli.py
PURPOSE: CLI script / dedicated Kubernetes Job for Alembic migrations and offline demo seeding.
"""

import logging
import os

from alembic import command
from alembic.config import Config

from saas_app.db import SessionLocal
from saas_app.seed import seed_database
from saas_app.sla_accounts import ensure_sla_monitor_accounts

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("saas-seed-job")


def run_migrations() -> None:
    alembic_cfg = Config("alembic.ini")
    logger.info("Running Alembic migrations (upgrade head)...")
    command.upgrade(alembic_cfg, "head")


def main() -> None:
    run_migrations()
    sla_password = os.getenv("SLA_PATIENT_PASSWORD", "")
    sla_device_key = os.getenv("SLA_DEVICE_KEY", "")
    if sla_password and sla_device_key:
        with SessionLocal() as db:
            ensure_sla_monitor_accounts(db, sla_password, sla_device_key)
    run_demo_seed = os.getenv("RUN_DEMO_SEED", "true").lower() in ("1", "true", "yes")
    if not run_demo_seed:
        logger.info("RUN_DEMO_SEED=false: migrations completed without demo data.")
        return

    with SessionLocal() as db:
        device_keys = seed_database(
            db,
            patient_pw=os.getenv("DEMO_PATIENT_PASSWORD"),
            doctor_pw=os.getenv("DEMO_DOCTOR_PASSWORD"),
            manager_pw=os.getenv("DEMO_MANAGER_PASSWORD"),
        )

    # Plaintext device keys exist only here and for a single run (rule 17):
    # they are printed once on the Job's stdout, which `make seed-demo` uses to create the Secret
    # `device-keys`. The database keeps only the SHA-256 hash.
    for username, key in device_keys.items():
        print(f"DEVICE_KEY {username} {key}", flush=True)


if __name__ == "__main__":
    main()
