"""
FILE: saas_app/sla_accounts.py
PURPOSE: Test accounts of the SLA monitor, created (or realigned with the Secrets) by the seed Job.

- a deactivated reference doctor (cannot log in): it only serves as the doctor of the
  test patient, who like every patient must have one;
- the test patient, with consent, password and simulated device key taken from the
  Secret `sla-monitor-secrets`.
Both are flagged as test accounts: the center statistics and the training data
do not count them.
"""

import logging
import secrets
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import hash_device_key, hash_password
from saas_app.models import Device, Patient, User

logger = logging.getLogger("saas-seed-job")

SLA_PATIENT_USERNAME = "sla-monitor"
SLA_DOCTOR_USERNAME = "sla-monitor-doctor"
SLA_PATIENT_CODE = "SLA-MONITOR"


def ensure_sla_monitor_accounts(db: Session, password: str, device_key: str) -> None:
    doctor = repo.get_user_by_username(db, SLA_DOCTOR_USERNAME)
    if doctor is None:
        doctor = User(username=SLA_DOCTOR_USERNAME, password_hash=hash_password(secrets.token_urlsafe(24)),
                      role="doctor", is_active=False, status="active", is_test_account=True)
        db.add(doctor)
        db.flush()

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
        db.add(Device(patient_id=patient.id, key_hash=hash_device_key(device_key)))
        logger.info("[✓] SLA monitor test accounts created.")
    else:
        # The Secret stays the source: after a regeneration password and key are realigned.
        user.password_hash = hash_password(password)
        user.is_test_account = True
        patient = repo.get_patient_by_user_id(db, user.id)
        key_hash = hash_device_key(device_key)
        if patient is not None and not any(d.key_hash == key_hash and d.revoked_at is None
                                           for d in db.query(Device).filter(Device.patient_id == patient.id)):
            db.query(Device).filter(Device.patient_id == patient.id, Device.revoked_at.is_(None)).update(
                {Device.revoked_at: datetime.now(timezone.utc)})
            db.add(Device(patient_id=patient.id, key_hash=key_hash))
        logger.info("[✓] SLA monitor test accounts realigned with the Secret.")
    db.commit()
