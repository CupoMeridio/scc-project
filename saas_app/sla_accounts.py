"""
FILE: saas_app/sla_accounts.py
PURPOSE: Test accounts of the SLA monitor, created (or realigned with the Secrets) by the seed Job.

- a deactivated reference doctor (cannot log in): it only serves as the doctor of the
  test patient, who like every patient must have one;
- the test patient, with consent, the password taken from the Secret `sla-monitor-secrets`
  and a simulated CGM device, whose token is issued by the IAM at deploy time.
Both are flagged as test accounts: the center statistics and the training data
do not count them.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import hash_password
from saas_app.models import Patient, User
from saas_app.synthetic_accounts import ensure_device, ensure_test_doctor

logger = logging.getLogger("saas-seed-job")

SLA_PATIENT_USERNAME = "sla-monitor"
SLA_DOCTOR_USERNAME = "sla-monitor-doctor"
SLA_PATIENT_CODE = "SLA-MONITOR"


def ensure_sla_monitor_accounts(db: Session, password: str) -> None:
    doctor = ensure_test_doctor(db, SLA_DOCTOR_USERNAME)

    user = repo.get_user_by_username(db, SLA_PATIENT_USERNAME)
    if user is None:
        user = User(username=SLA_PATIENT_USERNAME, password_hash=hash_password(password), role="patient",
                    is_active=True, status="active", must_change_password=False, is_test_account=True)
        db.add(user)
        db.flush()
        patient = Patient(user_id=user.id, doctor_id=doctor.id, patient_code=SLA_PATIENT_CODE,
                          full_name="SLA monitor test patient", email="sla-monitor@diabetes-saas.local",
                          consent_given_at=datetime.now(timezone.utc))
        db.add(patient)
        db.flush()
        ensure_device(db, patient.id)
        logger.info("[✓] SLA monitor test accounts created.")
    else:
        # The Secret stays the source: after a regeneration the password is realigned.
        user.password_hash = hash_password(password)
        user.is_test_account = True
        patient = repo.get_patient_by_user_id(db, user.id)
        if patient is not None:
            ensure_device(db, patient.id)
        logger.info("[✓] SLA monitor test accounts realigned with the Secret.")
    db.commit()
