"""Retention and consent: withdrawal, deletion, test account data, identifying columns."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from saas_app import db as saas_db
from saas_app.auth import reset_rate_limiters
from saas_app.config import saas_settings
from saas_app.models import AuditLog, CgmReading, Device, MealPrediction, Patient, User
from tests.saas_helpers import login_client


def test_consent_withdrawal_stops_ingestion_and_retention_erases_everything(saas_env, monkeypatch):
    """Consent: mandatory at registration; after the withdrawal no new data and complete deletion."""
    from saas_app import queue_client as qc
    from saas_app import retention, worker
    from saas_app.auth import read_device_token
    from saas_app.models import Intervention, RefreshToken, RevokedToken

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    monkeypatch.setattr(worker, "SessionLocal", SessionLocal)
    doctor = login_client(app, "dr.rossi", "TestDoctor-2026!")
    payload = {
        "username": "patient_777", "email": "p777@diabetes-saas.local", "full_name": "Consent Patient",
        "patient_code": "777", "diet_carb_limit_g": 60,
    }
    assert doctor.post("/api/doctor/patients", json=payload).status_code == 422  # consent missing
    reg = doctor.post("/api/doctor/patients", json={**payload, "consent_confirmed": True})
    assert reg.status_code == 201
    patient_id = reg.json()["patient_id"]
    patient = login_client(app, "patient_777", reg.json()["temporary_password"])
    patient.post("/api/auth/change-password",
                 json={"old_password": reg.json()["temporary_password"], "new_password": "Consent-2026!"})

    device = read_device_token(reg.json()["device_token"])

    def sample(minutes_ago: int, glucose: float) -> str:
        ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
        return qc.encode_event({
            "device_id": int(device["sub"]), "patient_id": device["pid"], "patient_code": "777",
            "samples": [{"recorded_at": ts, "glucose_mmol": glucose, "insulin_u": 0.0,
                         "insulin_next_u": [0.0] * 6, "cho_rate": 0.0}],
        })

    worker.process_raw_message(sample(10, 6.1))
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient_id).count() == 1
        db.add(Intervention(patient_id=patient_id, doctor_id=db.get(Patient, patient_id).doctor_id,
                            intervention_type="reminder", cause="patient_behavior", notes="t",
                            created_at=datetime.now(timezone.utc)))
        db.commit()

    # Withdrawal recorded by the doctor: no new samples, the patient service no longer processes the data.
    out = doctor.post(f"/api/doctor/patients/{patient_id}/consent-withdrawal")
    assert out.status_code == 200
    listed = next(p for p in doctor.get("/api/doctor/patients").json() if p["patient_id"] == patient_id)
    assert listed["consent_withdrawn"] is True
    worker.process_raw_message(sample(5, 7.2))
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient_id).count() == 1
    assert patient.get("/api/patient/summary").status_code == 403
    assert patient.post("/api/patient/meals", json={"carbs_g": 30.0}).status_code == 403

    # Expired data of another patient and expired tokens.
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        other = db.query(Patient).filter(Patient.patient_code == "591").one()
        other_id = other.id
        erased_user_id = db.get(Patient, patient_id).user_id
        old = now - timedelta(days=saas_settings.RETENTION_DAYS + 1)
        db.add(CgmReading(patient_id=other.id, recorded_at=old, glucose_mmol=5.0, insulin_u=0.0,
                          insulin_next_u=[0.0] * 6, cho_rate=0.0))
        db.add(RevokedToken(jti="expired-jti", expires_at=now - timedelta(minutes=1)))
        db.add(RevokedToken(jti="valid-jti", expires_at=now + timedelta(minutes=10)))
        db.commit()
    with SessionLocal() as db:
        other_cgm = db.query(CgmReading).filter(CgmReading.patient_id == other_id).count()

    with SessionLocal() as db:
        summary = retention.run(db, now)
    assert summary["patients_erased"] == 1
    assert summary["cgm_readings"] >= 1 and summary["revoked_tokens"] >= 1
    with SessionLocal() as db:
        assert db.get(Patient, patient_id) is None
        assert db.query(User).filter(User.username == "patient_777").first() is None
        for model in (CgmReading, MealPrediction, Intervention, Device):
            assert db.query(model).filter(model.patient_id == patient_id).count() == 0
        assert db.query(RefreshToken).filter(RefreshToken.user_id == erased_user_id).count() == 0
        assert db.query(CgmReading).filter(CgmReading.patient_id == other_id).count() == other_cgm - 1
        assert {t.jti for t in db.query(RevokedToken).all()} >= {"valid-jti"}
        assert "expired-jti" not in {t.jti for t in db.query(RevokedToken).all()}
        erased = db.query(AuditLog).filter(AuditLog.action == "RETENTION_PATIENT_ERASED").one()
        assert erased.target_patient_id == patient_id and erased.actor_role == "system"
    # The account no longer exists.
    assert TestClient(app).post("/api/auth/login", json={"username": "patient_777", "password": "Consent-2026!"}).status_code == 401

def test_retention_keeps_test_account_data_only_two_days(saas_env):
    """The samples and meals of the SLA monitor patient last 2 days; the real ones do not."""
    from saas_app import retention
    from saas_app.sla_accounts import ensure_sla_monitor_accounts

    _, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=3)
    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2026!")
        test_patient = db.query(Patient).filter(Patient.patient_code == "SLA-MONITOR").one()
        real_patient = db.query(Patient).filter(Patient.patient_code != "SLA-MONITOR").first()
        for patient in (test_patient, real_patient):
            db.add(CgmReading(patient_id=patient.id, recorded_at=old, glucose_mmol=6.0, insulin_u=0.0,
                              insulin_next_u=[0.0] * 6, cho_rate=0.0))
        db.commit()
        test_id, real_id = test_patient.id, real_patient.id

    with SessionLocal() as db:
        summary = retention.run(db, now)
    assert summary["test_cgm_readings"] == 1
    with SessionLocal() as db:
        assert db.query(CgmReading).filter(CgmReading.patient_id == test_id).count() == 0
        assert db.query(CgmReading).filter(CgmReading.patient_id == real_id,
                                           CgmReading.recorded_at == old).count() == 1

def test_patient_service_never_reads_patient_identity_columns(saas_env):
    """
    The saas_patient role cannot read the patients' name and email: no query served
    by the patient routes (also after a commit, when the ORM would reload the objects)
    may touch those columns. SQLite has no per-column permissions, so a hook simulates them.
    """
    from sqlalchemy import event

    app, _, _, _ = saas_env
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Patient591New!"},
    ).status_code == 200

    forbidden = ("patients.full_name", "patients.email", "doctor_profiles.email")
    seen: list[str] = []

    def _deny_identity_columns(conn, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if any(col in lowered for col in forbidden):
            seen.append(statement)
            raise PermissionError("permission denied for table patients")

    event.listen(saas_db.engine, "before_cursor_execute", _deny_identity_columns)
    try:
        summary = p_client.get("/api/patient/summary")
        assert summary.status_code == 200, summary.text
        assert "full_name" not in summary.json()
        assert summary.json()["doctor_name"]
        assert p_client.post("/api/patient/meals", json={"carbs_g": 20.0}).status_code == 200
        assert p_client.get("/api/patient/history?range=week").status_code == 200
    finally:
        event.remove(saas_db.engine, "before_cursor_execute", _deny_identity_columns)
    assert seen == []
