"""Flussi clinici: pasti e predizione, profilo insulinico, medico (triage, interventi), seed del dataset."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from saas_app import db as saas_db
from saas_app import repositories as saas_repo
from saas_app.config import saas_settings
from saas_app.models import AuditLog, CgmReading, MealPrediction, Patient
from saas_app.seed import seed_database
from tests.saas_helpers import login_client


def test_patient_meal_custom_targets_and_atomic_audit(saas_env):
    app, SessionLocal, _, _ = saas_env
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    # N3: al primo accesso il server impone il cambio della password temporanea.
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    d_bianchi = login_client(app, "dr.bianchi", "TestDoctor-2026!")

    summary = p_client.get("/api/patient/summary")
    assert summary.status_code == 200
    assert summary.json()["patient_code"] == "591"

    # Il medico abbassa target_max_mmol a 6.5 -> la previsione sopra 6.5 deve attivare RISK_OF_HYPERGLYCEMIA
    patients = d_bianchi.get("/api/doctor/patients").json()
    p591_id = next(p["patient_id"] for p in patients if p["patient_code"] == "591")
    assert d_bianchi.patch(
        f"/api/doctor/patients/{p591_id}/diet",
        json={"diet_carb_limit_g": 60.0, "target_min_mmol": 4.0, "target_max_mmol": 6.5},
    ).status_code == 200

    meal = p_client.post("/api/patient/meals", json={"carbs_g": 80.0})
    assert meal.status_code == 200
    data = meal.json()
    if data["forecasted_glucose_mmol_l"] >= 6.5:
        assert data["outcome_code"] == "RISK_OF_HYPERGLYCEMIA"
        assert data["doctor_flag"] is True

    for rng in ("week", "month", "year"):
        hist = p_client.get(f"/api/patient/history?range={rng}")
        assert hist.status_code == 200
        assert len(hist.json()["readings"]) > 0

    with SessionLocal() as db:
        audits = db.query(AuditLog).all()
        assert any(a.action == "PATIENT_DECLARE_MEAL" for a in audits)

def test_doctor_ownership_conflict_and_intervention(saas_env):
    app, SessionLocal, _, _ = saas_env
    rossi = login_client(app, "dr.rossi", "TestDoctor-2026!")
    bianchi = login_client(app, "dr.bianchi", "TestDoctor-2026!")

    rossi_codes = {p["patient_code"] for p in rossi.get("/api/doctor/patients").json()}
    assert "540" in rossi_codes and "591" not in rossi_codes

    p591_id = next(p["patient_id"] for p in bianchi.get("/api/doctor/patients").json() if p["patient_code"] == "591")
    # P6: accesso a paziente non assegnato → 404 (non rivela esistenza) + audit DOCTOR_ACCESS_DENIED
    denied = rossi.get(f"/api/doctor/patients/{p591_id}")
    assert denied.status_code == 404
    with SessionLocal() as db:
        denied_audits = db.query(AuditLog).filter(AuditLog.action == "DOCTOR_ACCESS_DENIED").all()
        assert len(denied_audits) >= 1
        assert denied_audits[-1].target_patient_id == p591_id

    # Paziente inesistente: stesso 404, non rivela esistenza
    assert rossi.get("/api/doctor/patients/99999").status_code == 404

    iv_res = bianchi.post(
        f"/api/doctor/patients/{p591_id}/interventions",
        json={
            "intervention_type": "diet_change",
            "cause": "patient_behavior",
            "notes": "Ridotti carboidrati a cena.",
            "new_diet_carb_limit_g": 45.0,
        },
    )
    assert iv_res.status_code == 201
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}").json()
    assert detail["diet_carb_limit_g"] == 45.0

    # Registrazione nuovo paziente + errore 409 su duplicato (la password è generata dal server, N3)
    new_payload = {
        "username": "patient_999",
        "email": "p999@diabetes-saas.local",
        "full_name": "Nuovo Paziente Test",
        "patient_code": "999",
        "consent_confirmed": True,
        "diet_carb_limit_g": 55.0,
    }
    reg = rossi.post("/api/doctor/patients", json=new_payload)
    assert reg.status_code == 201
    assert rossi.post("/api/doctor/patients", json=new_payload).status_code == 409

    # Il paziente accede con la password temporanea e la cambia al primo accesso (N3).
    temp_password = reg.json()["temporary_password"]
    new_p = login_client(app, "patient_999", temp_password)
    assert new_p.post(
        "/api/auth/change-password",
        json={"old_password": temp_password, "new_password": "Paziente999Nuova!"},
    ).status_code == 200
    meal = new_p.post("/api/patient/meals", json={"carbs_g": 40.0})
    assert meal.status_code == 200
    assert meal.json()["outcome_code"] == "NO_RECENT_DATA"

def test_no_recent_data_uses_null_and_is_excluded_from_stats(saas_env):
    """N5: il pasto senza dati recenti ha valori nulli (non 0.0) e non entra in conteggi, MAE, distribuzione e bias."""
    app, SessionLocal, _, _ = saas_env
    manager = login_client(app, "manager", "TestManager-2026!")
    doctor = login_client(app, "dr.rossi", "TestDoctor-2026!")

    # Paziente nuovo, nessuna lettura CGM: ogni pasto ricade in NO_RECENT_DATA.
    reg = doctor.post(
        "/api/doctor/patients",
        json={
            "username": "patient_888",
            "email": "p888@diabetes-saas.local",
            "full_name": "Paziente Senza Sensore",
            "patient_code": "888",
            "consent_confirmed": True,
            "diet_carb_limit_g": 60,
        },
    )
    assert reg.status_code == 201, reg.text
    temp_password = reg.json()["temporary_password"]
    p_client = login_client(app, "patient_888", temp_password)
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": temp_password, "new_password": "SenzaSensore123!"},
    ).status_code == 200

    before = manager.get("/api/manager/dashboard").json()
    assert before["aggregates_generated_at"] is not None  # punto 12: data della vista aggregata

    meal = p_client.post("/api/patient/meals", json={"carbs_g": 45.0})
    assert meal.status_code == 200
    body = meal.json()
    assert body["outcome_code"] == "NO_RECENT_DATA"
    # Nessun 0.0 inventato: i valori mancanti sono nulli.
    assert body["current_glucose_mmol_l"] is None
    assert body["current_glucose_mg_dl"] is None
    assert body["forecasted_glucose_mmol_l"] is None
    assert body["forecasted_glucose_mg_dl"] is None
    assert body["risk_class"] is None
    # RF07: il flag al medico è previsto solo per iper e ipoglicemia previste.
    assert body["doctor_flag"] is False

    history = p_client.get("/api/patient/history?range=week").json()
    record = next(m for m in history["meals"] if m["outcome_code"] == "NO_RECENT_DATA")
    assert record["current_glucose_mmol"] is None
    assert record["forecasted_glucose_mmol"] is None
    assert record["risk_class"] is None
    assert record["doctor_flag"] is False
    # Il medico non riceve segnalazioni per un pasto senza previsione (RF07).
    listed = next(p for p in doctor.get("/api/doctor/patients").json() if p["patient_code"] == "888")
    assert listed["active_flags_count"] == 0

    # Il record NO_RECENT_DATA non entra nelle statistiche aggregate del manager.
    after = manager.get("/api/manager/dashboard").json()
    assert after["total_meals_predictions"] == before["total_meals_predictions"]
    assert after["aggregated_risk_distribution"] == before["aggregated_risk_distribution"]
    assert after["avg_prediction_mae_mmol"] == before["avg_prediction_mae_mmol"]

    # Anche un record NO_RECENT_DATA "sporco" (con actual/forecast valorizzati, come farebbe
    # un backfill errato) deve restare fuori da MAE, distribuzione e bias: lo inseriamo a mano.
    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "888")
        now = datetime.now(timezone.utc)
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=now,
                carbs_g=30.0,
                current_glucose_mmol=None,
                forecasted_glucose_mmol=99.0,
                actual_glucose_30m_mmol=1.0,
                risk_class=None,
                outcome_code="NO_RECENT_DATA",
                outcome_message="record sporco di test",
                doctor_flag=True,
                model_version="none",
            )
        )
        # Un pasto reale con coppia previsione/reale, per il calcolo del bias.
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=now,
                carbs_g=40.0,
                current_glucose_mmol=6.0,
                forecasted_glucose_mmol=8.0,
                actual_glucose_30m_mmol=6.0,
                risk_class=4,
                outcome_code="PROCEED_REGULAR",
                outcome_message="ok",
                doctor_flag=False,
                model_version="1.0.0",
            )
        )
        db.commit()

    after2 = manager.get("/api/manager/dashboard").json()
    # Solo il pasto reale entra nel conteggio (la distribuzione per classe ha la sua soglia,
    # verificata in test_aggregated_views_hide_groups_below_five_patients).
    assert after2["total_meals_predictions"] == before["total_meals_predictions"] + 1

    # Bias del medico per il paziente 888: solo il pasto reale (8.0 - 6.0 = 2.0 mmol/L).
    patients = doctor.get("/api/doctor/patients").json()
    p888_id = next(p["patient_id"] for p in patients if p["patient_code"] == "888")
    detail = doctor.get(f"/api/doctor/patients/{p888_id}").json()
    assert detail["trends"]["mean_prediction_error_mmol"] == 2.0

def test_p9_ground_truth_backfill_and_optional_mae(saas_env):
    """P9: il worker riempie actual_glucose_30m_mmol a +30 min; senza coppie MAE e bias sono nulli."""
    app, SessionLocal, _, _ = saas_env
    from saas_app.schemas import CgmIngestRequest
    from saas_app.services.ingestion_service import persist_sample

    manager = login_client(app, "manager", "TestManager-2026!")
    doctor = login_client(app, "dr.rossi", "TestDoctor-2026!")

    # Nessuna coppia previsione/reale nel database: il MAE non è 0.0 ma nullo.
    with SessionLocal() as db:
        db.execute(delete(MealPrediction))
        db.commit()
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] is None

    # Nuovo paziente con un pasto dichiarato 30 minuti fa e senza verità a terra.
    reg = doctor.post(
        "/api/doctor/patients",
        json={
            "username": "patient_901",
            "email": "p901@diabetes-saas.local",
            "full_name": "Paziente Backfill",
            "patient_code": "901",
            "consent_confirmed": True,
            "diet_carb_limit_g": 60,
        },
    )
    assert reg.status_code == 201, reg.text
    patient_id = reg.json()["patient_id"]

    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "901")
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=datetime.now(timezone.utc) - timedelta(minutes=30),
                carbs_g=40.0,
                current_glucose_mmol=6.0,
                forecasted_glucose_mmol=8.0,
                actual_glucose_30m_mmol=None,
                risk_class=4,
                outcome_code="PROCEED_REGULAR",
                outcome_message="ok",
                doctor_flag=False,
                model_version="1.0.0",
            )
        )
        db.commit()

    # Senza verità a terra il MAE resta nullo e il modello non è dichiarato "allineato".
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] is None
    trends = doctor.get(f"/api/doctor/patients/{patient_id}").json()["trends"]
    assert trends["mean_prediction_error_mmol"] is None
    assert "Dati insufficienti" in trends["model_bias_label"]

    # Il worker salva la lettura CGM a +30 min: la verità a terra viene assegnata.
    with SessionLocal() as db:
        patient = saas_repo.get_patient_by_code(db, "901")
        persist_sample(
            db,
            CgmIngestRequest(
                patient_code="901", glucose_mmol=6.0, insulin_next_u=[0.0] * 6,
                recorded_at=datetime.now(timezone.utc),
            ),
            patient,
        )
        refreshed = db.execute(
            select(MealPrediction).where(MealPrediction.patient_id == patient.id)
        ).scalar_one()
        assert refreshed.actual_glucose_30m_mmol == 6.0

    # Coppia previsione 8.0 / reale 6.0: MAE e bias attesi 2.0 mmol/L.
    assert manager.get("/api/manager/dashboard").json()["avg_prediction_mae_mmol"] == 2.0
    trends = doctor.get(f"/api/doctor/patients/{patient_id}").json()["trends"]
    assert trends["mean_prediction_error_mmol"] == 2.0


def test_history_is_downsampled_for_month_and_year():
    """P11: month/year non devono restituire una lettura ogni 5 minuti."""
    from types import SimpleNamespace

    from saas_app.services.patient_service import _cgm_points

    base = datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc)
    readings = [
        SimpleNamespace(
            recorded_at=base + timedelta(minutes=5 * i),
            glucose_mmol=6.0 + i / 100.0,
            insulin_u=1.0,
            cho_rate=0.0,
        )
        for i in range(120)
    ]

    assert len(_cgm_points(readings, "week")) == 120
    assert len(_cgm_points(readings, "month")) == 11  # 00:05..10:00 -> 11 bucket orari
    assert len(_cgm_points(readings, "year")) == 1

def test_meal_accepts_only_carbohydrates(saas_env):
    """RF03: il paziente dichiara solo i carboidrati; un campo insulina viene rifiutato dal server."""
    app, _, _, _ = saas_env
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    resp = p_client.post("/api/patient/meals", json={"carbs_g": 50.0, "insulin_u": 2.0})
    assert resp.status_code == 422
    assert p_client.post("/api/patient/meals", json={"carbs_g": 50.0}).status_code == 200

def test_exogenous_insulin_comes_from_device_profile():
    """§1.4: I(t..t+6) è il profilo comunicato dal dispositivo, usato così com'è (niente valori costanti)."""
    from saas_app.clinical import build_exogenous_vector

    profile = [0.4, 0.4, 0.405, 0.46, 0.594, 0.786, 1.014]  # 540-ws-training, riga 6516
    exog = build_exogenous_vector(carbs_g=45.0, insulin_profile_u=profile)
    assert len(exog) == 14
    assert exog[0::2] == profile
    with pytest.raises(ValueError):
        build_exogenous_vector(carbs_g=45.0, insulin_profile_u=[1.0])

def test_meal_prediction_uses_insulin_profile_of_last_reading(saas_env):
    """Il vettore inviato al modello contiene I(t) e I(t+1..t+6) dell'ultima lettura del dispositivo."""
    app, SessionLocal, monkeypatch, _ = saas_env
    from saas_app.services import patient_service

    profile_next = [1.3, 1.6, 2.0, 2.4, 2.7, 2.9]
    with SessionLocal() as db:
        patient = db.query(Patient).filter(Patient.patient_code == "591").one()
        last = (
            db.query(CgmReading)
            .filter(CgmReading.patient_id == patient.id)
            .order_by(CgmReading.recorded_at.desc())
            .first()
        )
        last.insulin_u = 1.1
        last.insulin_next_u = profile_next
        db.commit()

    captured = {}
    real_call = patient_service.call_ml_predict

    def spy(patient_code, glucose_history, exogenous_inputs):
        captured["exog"] = exogenous_inputs
        return real_call(patient_code, glucose_history, exogenous_inputs)

    monkeypatch.setattr(patient_service, "call_ml_predict", spy)
    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    assert p_client.post("/api/patient/meals", json={"carbs_g": 40.0}).status_code == 200
    assert captured["exog"][0::2] == [1.1] + profile_next

def test_carb_load_limit_matches_prediction_service():
    """Il servizio paziente usa lo stesso tetto CHO che il servizio di previsione applica all'input."""
    from app.schemas import CHO_RATE_MAX as ML_CHO_RATE_MAX
    from saas_app.clinical import (
        CHO_RATE_MAX,
        build_exogenous_vector,
        carb_load_exceeds_model_range,
    )

    assert CHO_RATE_MAX == ML_CHO_RATE_MAX
    # Un pasto singolo, anche al massimo consentito (300 g), resta nell'intervallo del modello.
    assert not carb_load_exceeds_model_range(build_exogenous_vector(300.0, [0.0] * 7))
    # Anche 300 g dichiarati 40 minuti prima (picco, circa 11) più un pasto piccolo restano dentro.
    assert not carb_load_exceeds_model_range(build_exogenous_vector(10.0, [0.0] * 7, [(300.0, 40.0)]))
    # Due pasti da 300 g a 40 minuti di distanza lo superano (circa 20 a +30 minuti).
    assert carb_load_exceeds_model_range(build_exogenous_vector(300.0, [0.0] * 7, [(300.0, 40.0)]))
    # Come nello stress test con un solo account: decine di pasti da 45 g in pochi secondi.
    assert carb_load_exceeds_model_range(build_exogenous_vector(45.0, [0.0] * 7, [(45.0, 0.1)] * 20))

def test_meal_over_model_carb_range_is_refused_without_prediction(saas_env):
    """
    Pasti delle ultime ore che si sommano oltre l'intervallo del modello: 422 con un messaggio
    per il paziente, nessuna chiamata al servizio di previsione e nessun pasto registrato
    (prima il servizio rispondeva 503 "servizio ML non disponibile").
    """
    app, SessionLocal, monkeypatch, _ = saas_env
    from saas_app.services import patient_service

    p_client = login_client(app, "patient_591", "TestPatient-2026!")
    assert p_client.post(
        "/api/auth/change-password",
        json={"old_password": "TestPatient-2026!", "new_password": "Paziente591Nuova!"},
    ).status_code == 200
    first = p_client.post("/api/patient/meals", json={"carbs_g": 300.0})
    assert first.status_code == 200
    with SessionLocal() as db:
        meal = db.get(MealPrediction, first.json()["meal_id"])
        meal.declared_at = meal.declared_at - timedelta(minutes=40)
        db.commit()
        meals_before = db.query(MealPrediction).count()

    def no_call(*_args, **_kwargs):
        raise AssertionError("il servizio di previsione non deve essere chiamato")

    monkeypatch.setattr(patient_service, "call_ml_predict", no_call)
    resp = p_client.post("/api/patient/meals", json={"carbs_g": 300.0})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "CARB_LOAD_OUT_OF_RANGE"
    with SessionLocal() as db:
        assert db.query(MealPrediction).count() == meals_before

def test_cgm_ingest_requires_insulin_profile(saas_env):
    """Il dispositivo deve inviare I(t+1..t+6): senza profilo la lettura è rifiutata."""
    app, _, _, device_keys = saas_env
    client = TestClient(app)
    headers = {"X-Device-Key": device_keys["patient_591"]}
    base = {"patient_code": "591", "glucose_mmol": 6.8, "insulin_u": 1.0, "cho_rate": 0.0}
    assert client.post("/api/cgm/ingest", json=base, headers=headers).status_code == 422
    short = dict(base, insulin_next_u=[1.0] * 5)
    assert client.post("/api/cgm/ingest", json=short, headers=headers).status_code == 422

_OHIO_540_ROW_800_CHO = [0.0, 0.62877905, 1.1097912, 1.4690808, 1.7286124, 1.9068688, 2.019367]

_OHIO_540_ROW_829_CHO = [0.55063695, 1.0542524, 1.4319124, 1.706264, 1.8963708, 2.018243, 2.0852914]

def test_exogenous_carbs_match_training_hovorka_profile():
    """Item 2: i grammi dichiarati producono lo stesso profilo CHO visto dal modello in training."""
    from saas_app.clinical import build_exogenous_vector

    exog = build_exogenous_vector(carbs_g=57.0, insulin_profile_u=[1.0] * 7)
    assert exog[1::2] == pytest.approx(_OHIO_540_ROW_800_CHO, abs=1e-4)

def test_exogenous_carbs_include_previous_meals_tail():
    """I pasti precedenti si sommano al nuovo profilo, come nelle colonne CHO del dataset."""
    from saas_app.clinical import build_exogenous_vector

    exog = build_exogenous_vector(
        carbs_g=50.0,
        insulin_profile_u=[1.0] * 7,
        previous_meals=[(57.0, 145.0)],
    )
    assert exog[1::2] == pytest.approx(_OHIO_540_ROW_829_CHO, abs=1e-4)
    # Pasti più vecchi della memoria del modello non contribuiscono.
    assert build_exogenous_vector(0.0, [1.0] * 7, [(80.0, 400.0)])[1::2] == [0.0] * 7

def _write_fake_ohio_csv(path, meals, n_rows=40):
    """CSV con lo schema OhioT1DM: CHO generato con il profilo di Hovorka dei pasti dati."""
    import csv as _csv

    from saas_app.clinical import hovorka_cho_rate

    def g(j):
        return round(6.0 + 0.05 * j, 4)

    def ins(j):
        return round(1.0 + 0.01 * j, 4)

    def cho(j):
        return round(sum(hovorka_cho_rate(grams, 5.0 * (j - m)) for m, grams in meals), 7)

    header = [f"G(t-{k})" for k in range(12, 0, -1)] + ["G(t)", "I(t)", "CHO(t)"]
    for k in range(1, 7):
        header += [f"I(t+{k})", f"CHO(t+{k})"]
    header += ["G(t+6)"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = _csv.writer(f)
        w.writerow(header)
        for i in range(n_rows):
            row = [g(i - k) for k in range(12, 0, -1)] + [g(i), ins(i), cho(i)]
            for k in range(1, 7):
                row += [ins(i + k), cho(i + k)]
            row += [g(i + 6)]
            w.writerow(row)
    return g

def test_detect_dataset_meals_recovers_grams_and_time(tmp_path):
    """Punto 3: i pasti demo sono quelli reali del CSV, ricavati dalla curva CHO (grammi e riga)."""
    import csv as _csv

    from saas_app.seed import detect_dataset_meals

    path = tmp_path / "540" / "540-ws-testing(t+30).csv"
    _write_fake_ohio_csv(path, meals=[(5, 40.0), (20, 30.0)])
    with open(path, encoding="utf-8") as f:
        rows = list(_csv.DictReader(f))
    assert detect_dataset_meals(rows) == [(5, 40.0), (20, 30.0)]
    # Righe senza pasti: nessun pasto inventato.
    _write_fake_ohio_csv(path, meals=[])
    with open(path, encoding="utf-8") as f:
        assert detect_dataset_meals(list(_csv.DictReader(f))) == []

def test_seed_demo_meals_use_real_model_predictions(tmp_path, monkeypatch):
    """Punto 3: le previsioni dei pasti demo vengono dal modello, non da G(t+6) + bias."""
    from saas_app.clinical import MlPredictResponse

    # 80 righe: il seed legge solo le prime 40 (replay), che contengono entrambi i pasti.
    g = _write_fake_ohio_csv(
        tmp_path / "data" / "540" / "540-ws-testing(t+30).csv", meals=[(5, 40.0), (20, 30.0)], n_rows=80
    )
    monkeypatch.setattr(saas_settings, "DATASET_DIR", str(tmp_path / "data"))
    calls = []

    def fake_predict(patient_code, glucose_history, exogenous_inputs):
        calls.append((patient_code, glucose_history, exogenous_inputs))
        return MlPredictResponse(
            patient_id=f"patient_{patient_code}",
            current_glucose_mmol_l=glucose_history[-1],
            forecasted_glucose_mmol_l=7.7,
            risk_class=4,
            model_version="9.9.9",
        )

    engine = saas_db.build_engine(f"sqlite:///{tmp_path / 'seed_meals.db'}")
    saas_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionLocal() as db:
        seed_database(
            db,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
            predict=fake_predict,
        )
        patient = saas_repo.get_patient_by_code(db, "540")
        meals = (
            db.query(MealPrediction)
            .filter(MealPrediction.patient_id == patient.id)
            .order_by(MealPrediction.declared_at)
            .all()
        )
        assert [m.carbs_g for m in meals] == [40.0, 30.0]
        assert all(m.forecasted_glucose_mmol == 7.7 and m.model_version == "9.9.9" for m in meals)
        assert [m.actual_glucose_30m_mmol for m in meals] == [round(g(11), 2), round(g(26), 2)]
        # Solo il paziente con CSV ha pasti: per gli altri nessun pasto inventato.
        assert db.query(MealPrediction).count() == 2
        # Punto 4: nel DB entra solo la metà di replay del CSV di testing.
        assert db.query(CgmReading).filter(CgmReading.patient_id == patient.id).count() == 40

    assert [c[0] for c in calls] == ["540", "540"]
    # Il secondo pasto include la coda del primo, come nel CSV (CHO(t) > 0 alla riga 20).
    assert calls[1][2][1] > 0.0

def test_seed_without_ml_service_creates_no_meals(tmp_path, monkeypatch):
    """Punto 3: se il modello non risponde il seed non inventa previsioni."""
    from saas_app.ml_client import MlServiceUnavailableError

    _write_fake_ohio_csv(tmp_path / "data" / "540" / "540-ws-testing(t+30).csv", meals=[(5, 40.0)])
    monkeypatch.setattr(saas_settings, "DATASET_DIR", str(tmp_path / "data"))

    def down(*_args):
        raise MlServiceUnavailableError("down")

    engine = saas_db.build_engine(f"sqlite:///{tmp_path / 'seed_noml.db'}")
    saas_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionLocal() as db:
        seed_database(
            db,
            patient_pw="TestPatient-2026!",
            doctor_pw="TestDoctor-2026!",
            manager_pw="TestManager-2026!",
            predict=down,
        )
        assert db.query(MealPrediction).count() == 0
        assert db.query(CgmReading).count() > 0

def test_replay_and_heldout_rows_are_disjoint_with_gap():
    """Punto 4: la parte di replay (nel cluster) e quella held-out (benchmark) non si toccano."""
    from common.dataset_split import SPLIT_GAP_ROWS, heldout_rows, replay_rows

    rows = list(range(2734))  # righe del CSV di testing del paziente 540
    replay, heldout = replay_rows(rows), heldout_rows(rows)
    assert replay == rows[:1367]
    assert heldout[0] - replay[-1] == SPLIT_GAP_ROWS + 1
    assert heldout[-1] == rows[-1]
    # 12 righe di storia + 6 di orizzonte: nessuna finestra held-out riusa campioni del replay.
    assert SPLIT_GAP_ROWS >= 12 + 6

def test_doctor_reviews_flags_and_triage_uses_only_pending(saas_env):
    """RF09: il medico segna i flag come visti; colore e conteggio usano solo quelli da rivedere."""
    app, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()  # dr.bianchi
        p540 = db.query(Patient).filter(Patient.patient_code == "540").one()  # dr.rossi

        def flagged(patient, minutes_ago, code="RISK_OF_HYPERGLYCEMIA"):
            meal = MealPrediction(
                patient_id=patient.id,
                declared_at=now - timedelta(minutes=minutes_ago),
                carbs_g=90.0,
                current_glucose_mmol=9.0,
                forecasted_glucose_mmol=12.5,
                risk_class=6,
                outcome_code=code,
                outcome_message="test",
                doctor_flag=True,
                model_version="1.0.0",
            )
            db.add(meal)
            return meal

        m1, m2 = flagged(p591, 30), flagged(p591, 20)
        other = flagged(p540, 10)
        db.commit()
        ids = (m1.id, m2.id, other.id)
        p591_id = p591.id

    bianchi = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    rossi = login_client(app, "dr.rossi", "TestDoctor-2026!")

    def listed():
        return next(p for p in bianchi.get("/api/doctor/patients").json() if p["patient_id"] == p591_id)

    assert listed()["active_flags_count"] == 2
    assert listed()["status_color"] == "red"
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}").json()
    assert [f["id"] for f in detail["pending_flags"]] == [ids[1], ids[0]]

    # Un medico non può rivedere i flag di un paziente non suo (404, come per la lettura).
    assert rossi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={}).status_code == 404
    # Il pasto di un altro paziente passato tra gli id non viene toccato.
    res = bianchi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={"meal_ids": [ids[0], ids[2]]})
    assert res.status_code == 200
    assert res.json() == {"reviewed": 1, "pending_flags_count": 1}
    assert listed()["active_flags_count"] == 1

    res = bianchi.post(f"/api/doctor/patients/{p591_id}/flags/review", json={})
    assert res.json() == {"reviewed": 1, "pending_flags_count": 0}
    assert listed()["active_flags_count"] == 0
    assert listed()["status_color"] != "red"
    assert bianchi.get(f"/api/doctor/patients/{p591_id}").json()["pending_flags"] == []
    # Campi extra rifiutati.
    assert bianchi.post(
        f"/api/doctor/patients/{p591_id}/flags/review", json={"meal_ids": [ids[0]], "all": True}
    ).status_code == 422

    with SessionLocal() as db:
        assert db.get(MealPrediction, ids[2]).flag_reviewed_at is None
        assert db.get(MealPrediction, ids[0]).flag_reviewed_at is not None
        assert db.query(AuditLog).filter(
            AuditLog.action == "DOCTOR_REVIEW_FLAGS", AuditLog.target_patient_id == p591_id
        ).count() == 2
        assert db.query(AuditLog).filter(
            AuditLog.action == "DOCTOR_ACCESS_DENIED", AuditLog.target_patient_id == p591_id
        ).count() >= 1

def test_doctor_detail_reports_deviations_and_trends(saas_env):
    """RF11/RF12: il dettaglio paziente espone le deviazioni previsto/misurato e i trend rilevati."""
    app, SessionLocal, _, _ = saas_env
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        p591 = db.query(Patient).filter(Patient.patient_code == "591").one()
        p591_id = p591.id
        db.query(MealPrediction).filter(MealPrediction.patient_id == p591_id).delete()
        limit = p591.diet_carb_limit_g
        # Tre sottostime ampie (previsto 6, misurato 8.5) e una previsione corretta, tutte sopra dieta.
        for hours_ago, forecast, actual in ((60, 6.0, 8.5), (40, 6.0, 8.5), (20, 6.0, 8.5), (5, 7.0, 7.2)):
            db.add(MealPrediction(
                patient_id=p591_id,
                declared_at=now - timedelta(hours=hours_ago),
                carbs_g=limit + 20,
                current_glucose_mmol=6.5,
                forecasted_glucose_mmol=forecast,
                actual_glucose_30m_mmol=actual,
                risk_class=4,
                outcome_code="PROCEED_WITH_WARNING",
                outcome_message="test",
                doctor_flag=False,
                model_version="1.0.0",
            ))
        # Un pasto senza dati recenti non entra nel confronto.
        db.add(MealPrediction(
            patient_id=p591_id,
            declared_at=now - timedelta(hours=1),
            carbs_g=10.0,
            current_glucose_mmol=None,
            forecasted_glucose_mmol=None,
            risk_class=None,
            outcome_code="NO_RECENT_DATA",
            outcome_message="test",
            doctor_flag=False,
            model_version="1.0.0",
        ))
        db.commit()

    bianchi = login_client(app, "dr.bianchi", "TestDoctor-2026!")
    detail = bianchi.get(f"/api/doctor/patients/{p591_id}?range=week").json()

    devs = detail["deviations"]
    assert len(devs) == 4
    assert [d["significant"] for d in devs] == [True, True, True, False]
    assert devs[0]["deviation_mmol"] == -2.5
    trends = detail["trends"]
    assert trends["evaluated_predictions"] == 4
    assert trends["significant_deviations_count"] == 3
    assert trends["underestimation_count"] == 3
    codes = {t["code"] for t in trends["detected_trends"]}
    assert {"RECURRING_UNDERESTIMATION", "FREQUENT_ABOVE_DIET"} <= codes
    assert "NONE" not in codes
