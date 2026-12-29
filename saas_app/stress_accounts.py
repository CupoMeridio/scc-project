"""
FILE: saas_app/stress_accounts.py
PURPOSE: Test patients of the stress test, created (or realigned with the Secret) by the seed Job.

The stress test spreads its load over many patients, so that the per-user limits stay active:
STRESS_PATIENTS patients (`stress-0001` ... with codes `STRESS-0001` ...), all with consent, the
password of the Secret `stress-test-secrets` and a CGM device whose token is issued by the IAM
(`device_cli token --test-prefix STRESS-`). Their readings come from the device simulator during the
test. They belong to a deactivated test doctor and are flagged as test accounts: the center
statistics and the training data do not count them.
"""

import logging
from datetime import datetime, timezone
from typing import Dict

from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import hash_password
from saas_app.models import Patient, User
from saas_app.synthetic_accounts import ensure_device, ensure_test_doctor

logger = logging.getLogger("saas-seed-job")

STRESS_DOCTOR_USERNAME = "stress-test-doctor"
STRESS_USERNAME_PREFIX = "stress-"
STRESS_CODE_PREFIX = "STRESS-"
MAX_STRESS_PATIENTS = 5000


def stress_username(index: int) -> str:
    return f"{STRESS_USERNAME_PREFIX}{index:04d}"


def stress_patient_code(index: int) -> str:
    return f"{STRESS_CODE_PREFIX}{index:04d}"


def ensure_stress_accounts(db: Session, count: int, password: str) -> int:
    """Create the missing test patients 1..count and realign the password of the existing ones.

    The accounts share one password, so a single hash is computed and reused: hashing it 1,000
    times would take minutes. Returns the number of patients created.
    """
    if not (1 <= count <= MAX_STRESS_PATIENTS):
        raise ValueError(f"STRESS_PATIENTS must be between 1 and {MAX_STRESS_PATIENTS}.")
    password_hash = hash_password(password)

    doctor = ensure_test_doctor(db, STRESS_DOCTOR_USERNAME)

    usernames = [stress_username(i) for i in range(1, count + 1)]
    existing: Dict[str, User] = {
        u.username: u for u in db.scalars(select(User).where(User.username.in_(usernames)))
    }
    now = datetime.now(timezone.utc)
    created = 0
    for index, username in enumerate(usernames, start=1):
        user = existing.get(username)
        if user is not None:
            # The Secret stays the source: after a regeneration the password is realigned.
            user.password_hash = password_hash
            user.is_active = True
            user.must_change_password = False
            user.is_test_account = True
            patient = repo.get_patient_by_user_id(db, user.id)
            if patient is not None:
                ensure_device(db, patient.id)
            continue
        user = User(username=username, password_hash=password_hash, role="patient", is_active=True,
                    status="active", must_change_password=False, is_test_account=True)
        db.add(user)
        db.flush()
        patient = Patient(user_id=user.id, doctor_id=doctor.id, patient_code=stress_patient_code(index),
                          full_name=f"Stress test patient {index:04d}",
                          email=f"{username}@diabetes-saas.local", consent_given_at=now)
        db.add(patient)
        db.flush()
        ensure_device(db, patient.id)
        created += 1
    db.commit()
    logger.info("[✓] Stress test patients: %d requested, %d created, %d realigned with the Secret.",
                count, created, count - created)
    return created
