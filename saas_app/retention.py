"""
FILE: saas_app/retention.py
PURPOSE: Daily retention job (GDPR): deletes the data past the retention period,
       all data of the patients who withdrew consent, and the expired tokens.

It runs with the saas_retention role, which can only delete (and read the columns needed
to pick the rows). Every deletion of personal data stays in the audit log.
"""

import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from saas_app.config import configure_logging, saas_settings
from saas_app.db import SessionLocal
from saas_app.models import (
    AuditLog,
    CgmReading,
    Device,
    Intervention,
    MealPrediction,
    Patient,
    RefreshToken,
    RevokedToken,
    SlaMeasure,
    User,
)

logger = logging.getLogger("retention-job")

# Test accounts (SLA monitor, stress test): their data has no clinical value and the
# monitor produces thousands of rows a day, so they are kept only for a few days.
TEST_ACCOUNT_RETENTION_DAYS = 2

# The job's deletions appear in the audit log with this system actor.
_SYSTEM_ACTOR_ID = 0
_SYSTEM_ROLE = "system"


def _audit(db: Session, action: str, run_id: str, patient_id=None) -> None:
    db.add(AuditLog(actor_user_id=_SYSTEM_ACTOR_ID, actor_role=_SYSTEM_ROLE, action=action,
                    target_patient_id=patient_id, request_id=run_id))


def _count(result) -> int:
    return int(result.rowcount or 0)


def erase_withdrawn_patients(db: Session, run_id: str) -> int:
    """All data of the patients who withdrew consent, account included."""
    rows = db.execute(
        select(Patient.id, Patient.user_id).where(Patient.consent_withdrawn_at.isnot(None))
    ).all()
    for patient_id, user_id in rows:
        for model in (CgmReading, MealPrediction, Intervention, Device):
            db.execute(delete(model).where(model.patient_id == patient_id))
        db.execute(delete(Patient).where(Patient.id == patient_id))
        db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
        db.execute(delete(User).where(User.id == user_id))
        _audit(db, "RETENTION_PATIENT_ERASED", run_id, patient_id)
    return len(rows)


def delete_expired_data(db: Session, run_id: str, now: datetime) -> Dict[str, int]:
    """Samples, meals and predictions past the retention period."""
    cutoff = now - timedelta(days=saas_settings.RETENTION_DAYS)
    counts = {
        "cgm_readings": _count(db.execute(delete(CgmReading).where(CgmReading.recorded_at < cutoff))),
        "meals_predictions": _count(db.execute(delete(MealPrediction).where(MealPrediction.declared_at < cutoff))),
        # SLA monitor measures: no personal data, same retention.
        "sla_measures": _count(db.execute(delete(SlaMeasure).where(SlaMeasure.measured_at < cutoff))),
    }
    if counts["cgm_readings"]:
        _audit(db, "RETENTION_EXPIRED_CGM_DELETED", run_id)
    if counts["meals_predictions"]:
        _audit(db, "RETENTION_EXPIRED_MEALS_DELETED", run_id)
    return counts


def delete_test_account_data(db: Session, now: datetime) -> Dict[str, int]:
    """Samples and meals of the test accounts past TEST_ACCOUNT_RETENTION_DAYS."""
    cutoff = now - timedelta(days=TEST_ACCOUNT_RETENTION_DAYS)
    test_patients = (
        select(Patient.id).join(User, User.id == Patient.user_id).where(User.is_test_account.is_(True))
    )
    return {
        "test_cgm_readings": _count(db.execute(
            delete(CgmReading).where(CgmReading.patient_id.in_(test_patients), CgmReading.recorded_at < cutoff)
        )),
        "test_meals_predictions": _count(db.execute(
            delete(MealPrediction).where(MealPrediction.patient_id.in_(test_patients),
                                         MealPrediction.declared_at < cutoff)
        )),
    }


def delete_expired_tokens(db: Session, now: datetime) -> Dict[str, int]:
    """Expired revocations and sessions: no longer useful (no personal data)."""
    return {
        "revoked_tokens": _count(db.execute(delete(RevokedToken).where(RevokedToken.expires_at < now))),
        "refresh_tokens": _count(db.execute(delete(RefreshToken).where(RefreshToken.expires_at < now))),
    }


def run(db: Session, now: datetime) -> Dict[str, int]:
    run_id = f"retention-{now:%Y%m%dT%H%M%SZ}"
    summary = {"patients_erased": erase_withdrawn_patients(db, run_id)}
    summary.update(delete_expired_data(db, run_id, now))
    summary.update(delete_test_account_data(db, now))
    summary.update(delete_expired_tokens(db, now))
    db.commit()
    return summary


def main() -> int:
    configure_logging()
    saas_settings.validate_security_secrets(require_jwt=False)
    try:
        with SessionLocal() as db:
            summary = run(db, datetime.now(timezone.utc))
    except Exception as exc:
        logger.error("Retention job failed: %s", exc)
        return 1
    logger.info("[✓] Retention completed (retention %d days): %s", saas_settings.RETENTION_DAYS, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
