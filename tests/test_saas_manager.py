"""Dashboard del manager: aggregati con soglia di privacy, SLA e account di monitoraggio."""

import json
from datetime import datetime, timedelta, timezone

from saas_app.auth import reset_rate_limiters
from saas_app.models import Device, MealPrediction, Patient, User
from tests.saas_helpers import login_client


def test_manager_dashboard_privacy_and_offline_sla(saas_env):
    app, _, monkeypatch, _ = saas_env
    m_client = login_client(app, "manager", "TestManager-2026!")

    res = m_client.get("/api/manager/dashboard")
    assert res.status_code == 200
    body_text = json.dumps(res.json())
    assert res.json()["service_available"] is True
    assert res.json()["ml_pods_online"] == 1
    assert "Marco Ferri" not in body_text
    assert "Alessandro Bruno" not in body_text
    assert "patient_591" not in body_text

    # Quando 0 pod ML sono raggiungibili, SLA non deve MAI risultare 100%
    def no_pods():
        return []

    from saas_app.services import manager_service
    monkeypatch.setattr(manager_service, "collect_ml_pod_metrics", no_pods)
    res_down = m_client.get("/api/manager/dashboard")
    assert res_down.status_code == 200
    assert res_down.json()["service_available"] is False
    assert res_down.json()["ml_pods_online"] == 0
    assert res_down.json()["overall_sla_compliance_rate"] == 0.0


def test_aggregated_views_hide_groups_below_five_patients(saas_env):
    """Vista aggregata: una classe compare solo con almeno 5 pazienti; gli account di test non contano."""
    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    manager = login_client(app, "manager", "TestManager-2026!")
    with SessionLocal() as db:
        patients = db.query(Patient).order_by(Patient.id).all()
        assert len(patients) >= 5
        now = datetime.now(timezone.utc)

        def meal(patient_id: int) -> MealPrediction:
            return MealPrediction(
                patient_id=patient_id, declared_at=now, carbs_g=30.0, current_glucose_mmol=12.0,
                forecasted_glucose_mmol=16.0, risk_class=7, outcome_code="PROCEED_REGULAR",
                outcome_message="t", doctor_flag=False, model_version="1.0.0",
            )

        # Classe 7 per 4 pazienti distinti (con più pasti ciascuno): sotto soglia.
        for p in patients[:4]:
            db.add(meal(p.id))
            db.add(meal(p.id))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["aggregated_risk_distribution"]["7"] == 0

    with SessionLocal() as db:
        fifth = db.query(Patient).order_by(Patient.id).all()[4]
        fifth_user_id = fifth.user_id
        db.add(meal(fifth.id))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["aggregated_risk_distribution"]["7"] == 9

    # Se il quinto è un account di test, il gruppo torna sotto soglia.
    with SessionLocal() as db:
        user = db.get(User, fifth_user_id)
        user.is_test_account = True
        db.commit()
    dashboard = manager.get("/api/manager/dashboard").json()
    assert dashboard["aggregated_risk_distribution"]["7"] == 0
    assert dashboard["small_group_suppressed"] is (dashboard["total_patients"] < 5)

def test_sla_monitor_accounts_are_test_accounts_and_follow_the_secret(saas_env):
    """Account dell'SLA monitor: paziente di test con consenso, chiave dal Secret, fuori dalle statistiche."""
    from saas_app.auth import hash_device_key
    from saas_app.sla_accounts import (
        SLA_DOCTOR_USERNAME,
        SLA_PATIENT_USERNAME,
        ensure_sla_monitor_accounts,
    )

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    manager = login_client(app, "manager", "TestManager-2026!")
    before = manager.get("/api/manager/dashboard").json()["total_patients"]

    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2026!", "device-key-1")
    monitor = login_client(app, SLA_PATIENT_USERNAME, "SlaMonitor-Pw-2026!")
    assert monitor.get("/api/auth/me").json()["must_change_password"] is False
    # Il medico di riferimento è disattivato: non entra.
    with SessionLocal() as db:
        assert db.query(User).filter(User.username == SLA_DOCTOR_USERNAME).one().is_active is False
    assert manager.get("/api/manager/dashboard").json()["total_patients"] == before

    # Nuovo Secret: password e chiave del dispositivo si riallineano, la vecchia chiave è revocata.
    with SessionLocal() as db:
        ensure_sla_monitor_accounts(db, "SlaMonitor-Pw-2027!", "device-key-2")
    with SessionLocal() as db:
        patient = db.query(Patient).filter(Patient.patient_code == "SLA-MONITOR").one()
        devices = {d.key_hash: d.revoked_at for d in db.query(Device).filter(Device.patient_id == patient.id)}
        assert devices[hash_device_key("device-key-2")] is None
        assert devices[hash_device_key("device-key-1")] is not None
    login_client(app, SLA_PATIENT_USERNAME, "SlaMonitor-Pw-2027!")

def test_manager_dashboard_summarises_sla_monitor_measures(saas_env):
    """Il cruscotto riassume le misure del monitor delle ultime 24 ore (disponibilità, p99, qualità)."""
    from saas_app.models import SlaMeasure

    app, SessionLocal, _, _ = saas_env
    reset_rate_limiters()
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for i in range(199):
            db.add(SlaMeasure(measured_at=now - timedelta(minutes=i), kind="forecast", ok=True,
                              status_code=200, latency_ms=100.0 + i))
        db.add(SlaMeasure(measured_at=now, kind="forecast", ok=False, status_code=503, latency_ms=5.0))
        db.add(SlaMeasure(measured_at=now - timedelta(days=2), kind="forecast", ok=False, status_code=503))
        db.add(SlaMeasure(measured_at=now, kind="ingest", ok=True, status_code=202, latency_ms=80.0))
        db.add(SlaMeasure(measured_at=now, kind="model", ok=False, status_code=200, detail="alert"))
        db.commit()

    manager = login_client(app, "manager", "TestManager-2026!")
    sla = manager.get("/api/manager/dashboard").json()["sla_monitor"]
    assert sla["forecast_checks"] == 200          # la misura di due giorni fa resta fuori
    assert sla["forecast_availability_pct"] == 99.5
    assert sla["forecast_p99_ms"] == 297.0        # nearest-rank sui soli controlli riusciti
    assert sla["ingest_checks"] == 1 and sla["ingest_ok_pct"] == 100.0
    assert sla["model_quality_status"] == "alert"

def test_measure_store_keeps_measures_until_database_answers(saas_env):
    """Misure tenute in memoria se PostgreSQL non risponde, poi scritte tutte insieme."""
    from saas_app import sla_monitor as sm
    from saas_app.models import SlaMeasure

    _, SessionLocal, _, _ = saas_env
    calls = {"n": 0}

    def flaky_factory():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database non raggiungibile")
        return SessionLocal()

    store = sm.MeasureStore(flaky_factory)
    store(SlaMeasure(measured_at=datetime.now(timezone.utc), kind="forecast", ok=True, latency_ms=10.0))
    store(SlaMeasure(measured_at=datetime.now(timezone.utc), kind="ingest", ok=True, latency_ms=20.0))
    with SessionLocal() as db:
        assert sorted(m.kind for m in db.query(SlaMeasure).all()) == ["forecast", "ingest"]
