"""
FILE: saas_app/sla_accounts.py
RUOLO: Account di test dell'SLA monitor, creati (o riallineati ai Secret) dal Job di seed.

- un medico di riferimento disattivato (non può entrare): serve solo come medico del
  paziente di test, che come ogni paziente deve averne uno;
- il paziente di test, con consenso, password e chiave del dispositivo simulato presi dal
  Secret `sla-monitor-secrets`.
Entrambi sono marcati come account di test: le statistiche del centro e i dati di training
non li contano.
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
                          full_name="Paziente di test dell'SLA monitor", email="sla-monitor@diabetes-saas.local",
                          consent_given_at=datetime.now(timezone.utc))
        db.add(patient)
        db.flush()
        db.add(Device(patient_id=patient.id, key_hash=hash_device_key(device_key)))
        logger.info("[✓] Account di test dell'SLA monitor creati.")
    else:
        # Il Secret resta la fonte: dopo una rigenerazione password e chiave si riallineano.
        user.password_hash = hash_password(password)
        user.is_test_account = True
        patient = repo.get_patient_by_user_id(db, user.id)
        key_hash = hash_device_key(device_key)
        if patient is not None and not any(d.key_hash == key_hash and d.revoked_at is None
                                           for d in db.query(Device).filter(Device.patient_id == patient.id)):
            db.query(Device).filter(Device.patient_id == patient.id, Device.revoked_at.is_(None)).update(
                {Device.revoked_at: datetime.now(timezone.utc)})
            db.add(Device(patient_id=patient.id, key_hash=key_hash))
        logger.info("[✓] Account di test dell'SLA monitor riallineati al Secret.")
    db.commit()
