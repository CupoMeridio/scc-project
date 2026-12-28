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
from saas_app.stress_accounts import ensure_stress_accounts

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("saas-seed-job")


def run_migrations() -> None:
    alembic_cfg = Config("alembic.ini")
    logger.info("Running Alembic migrations (upgrade head)...")
    command.upgrade(alembic_cfg, "head")


def main() -> None:
    run_migrations()
    sla_password = os.getenv("SLA_PATIENT_PASSWORD", "")
    if sla_password:
        with SessionLocal() as db:
            ensure_sla_monitor_accounts(db, sla_password)
    # Test patients of the stress test, only when the Secret `stress-test-secrets` exists.
    stress_password = os.getenv("STRESS_PATIENT_PASSWORD", "")
    stress_count = int(os.getenv("STRESS_PATIENTS", "0") or "0")
    if stress_password and stress_count > 0:
        with SessionLocal() as db:
            ensure_stress_accounts(db, stress_count, stress_password)
    run_demo_seed = os.getenv("RUN_DEMO_SEED", "true").lower() in ("1", "true", "yes")
    if not run_demo_seed:
        logger.info("RUN_DEMO_SEED=false: migrations completed without demo data.")
        return

    with SessionLocal() as db:
        patient_codes = seed_database(
            db,
            patient_pw=os.getenv("DEMO_PATIENT_PASSWORD"),
            doctor_pw=os.getenv("DEMO_DOCTOR_PASSWORD"),
            manager_pw=os.getenv("DEMO_MANAGER_PASSWORD"),
        )
    # The devices of these patients receive their tokens from the IAM (python -m saas_app.device_cli).
    logger.info("Demo patients with a CGM device: %s", ", ".join(patient_codes) or "none (seed already run)")


if __name__ == "__main__":
    main()
