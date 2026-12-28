"""
FILE: saas_app/synthetic_accounts.py
PURPOSE: Parts shared by the test accounts of the SLA monitor and of the stress test.

Every test patient belongs to a deactivated test doctor (a patient must have a doctor) and has a
CGM device, whose tokens are issued by the IAM.
"""

import secrets

from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import hash_password
from saas_app.models import Device, User


def ensure_test_doctor(db: Session, username: str) -> User:
    """The deactivated test doctor `username` (it cannot log in), created if missing."""
    doctor = repo.get_user_by_username(db, username)
    if doctor is None:
        doctor = User(username=username, password_hash=hash_password(secrets.token_urlsafe(24)),
                      role="doctor", is_active=False, status="active", is_test_account=True)
        db.add(doctor)
        db.flush()
    return doctor


def ensure_device(db: Session, patient_id: int) -> None:
    """Associate a CGM device with the patient if none is associated."""
    if repo.get_active_device_id(db, patient_id) is None:
        db.add(Device(patient_id=patient_id))
