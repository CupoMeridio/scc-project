"""
FILE: saas_app/seed.py
PURPOSE: Idempotent initial database seeding (RBAC demo accounts and real OhioT1DM series).
"""

import csv
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.dataset_split import ohio_csv_path, replay_rows
from saas_app import repositories as repo
from saas_app.auth import hash_password
from saas_app.clinical import (
    FORECAST_STEPS,
    HOVORKA_STEP_MIN,
    MlPredictResponse,
    build_exogenous_vector,
    hovorka_cho_rate,
    map_prediction_to_outcome,
)
from saas_app.config import saas_settings
from saas_app.ml_client import MlServiceUnavailableError, call_ml_predict
from saas_app.models import (
    CgmReading,
    Device,
    DoctorProfile,
    Intervention,
    MealPrediction,
    Patient,
    User,
)

logger = logging.getLogger("saas-api.seed")

PredictFn = Callable[[str, List[float], List[float]], MlPredictResponse]

_G_HIST = [f"G(t-{k})" for k in range(12, 0, -1)] + ["G(t)"]
# Minimum CHO(t+1) residual that marks a new meal: about 0.5 g of carbohydrates.
_MEAL_RESIDUAL_MIN = 0.005

DEMO_PATIENTS: List[Tuple[str, str, int, float]] = [
    # (patient_code, full_name, doctor_index 0|1, diet_carb_limit_g)
    ("540", "Marco Ferri", 0, 55.0),
    ("544", "Elena Conti", 0, 60.0),
    ("552", "Luca Moretti", 0, 65.0),
    ("559", "Giulia Rinaldi", 0, 50.0),
    ("563", "Davide Gallo", 0, 70.0),
    ("567", "Chiara Esposito", 0, 55.0),
    ("570", "Andrea Romano", 1, 60.0),
    ("575", "Sara Lombardi", 1, 50.0),
    ("584", "Matteo Greco", 1, 65.0),
    ("588", "Sofia Fontana", 1, 55.0),
    ("591", "Alessandro Bruno", 1, 60.0),
    ("596", "Federica De Luca", 1, 50.0),
]


def _load_patient_csv_rows(data_dir: Path, patient_code: str, max_rows: int = 180) -> List[dict]:
    """
    Read at most `max_rows` rows from the replay part only of the testing CSV
    (common/dataset_split.py): the held-out part never enters the cluster.
    """
    try:
        csv_path = ohio_csv_path(data_dir, patient_code, "testing")
    except FileNotFoundError:
        return []
    with open(csv_path, "r", encoding="utf-8") as f:
        rows = replay_rows(list(csv.DictReader(f)))
    return rows[:max_rows]


def _is_continuous(prev: dict, row: dict) -> bool:
    """Two CSV rows are consecutive (5 min) if their windows overlap exactly."""
    return (
        abs(float(row["G(t-1)"]) - float(prev["G(t)"])) < 1e-4
        and abs(float(row["CHO(t)"]) - float(prev["CHO(t+1)"])) < 1e-4
    )


def _segment_ids(rows: List[dict]) -> List[int]:
    """Number the runs of consecutive rows: a sensor gap opens a new run."""
    ids: List[int] = []
    for i, row in enumerate(rows):
        ids.append(0 if i == 0 else ids[-1] + (0 if _is_continuous(rows[i - 1], row) else 1))
    return ids


# Pause inserted in time where the CSV has a sensor gap: long enough for
# retraining (65 s tolerance on the 5 min step) not to build windows across it.
_SEGMENT_GAP_MIN = 30


def replay_timestamps(rows: List[dict], now: datetime) -> List[datetime]:
    """
    Times of the replay rows: one reading every 5 minutes, the last one at `now`, like a
    sensor that has been transmitting until now. Where two CSV rows are not consecutive
    (sensor gap in the dataset) a gap is left in time too, so the series in the
    database has the same continuity as the dataset and retraining can use all of it.
    """
    segments = _segment_ids(rows)
    out: List[datetime] = [now] * len(rows)
    for i in range(len(rows) - 2, -1, -1):
        step = 5 + (_SEGMENT_GAP_MIN if segments[i] != segments[i + 1] else 0)
        out[i] = out[i + 1] - timedelta(minutes=step)
    return out


def detect_dataset_meals(rows: List[dict]) -> List[Tuple[int, float]]:
    """
    Derive the real meals from the OhioT1DM CSV: returns (row index, grams) with the meal
    at instant t of the row, in the same convention as `build_exogenous_vector`.

    The CHO columns are the sum of the Hovorka profiles of the meals (see clinical.py), so
    a new meal is the CHO(t+1) residual not explained by the meals already found, and the grams
    are residual / profile of 1 g after 5 minutes. It starts only from a row with CHO(t) = 0
    (no unknown earlier meal) and starts over at every gap in the series.
    """
    unit = hovorka_cho_rate(1.0, HOVORKA_STEP_MIN)
    meals: List[Tuple[int, float]] = []
    active: List[Tuple[int, float]] = []
    clean = False
    for i, row in enumerate(rows):
        if i > 0 and not _is_continuous(rows[i - 1], row):
            clean, active = False, []
        if not clean:
            if float(row["CHO(t)"]) > 1e-6:
                continue
            clean, active = True, []
        expected = sum(
            hovorka_cho_rate(g, HOVORKA_STEP_MIN * (i - j + 1)) for j, g in active
        )
        residual = float(row["CHO(t+1)"]) - expected
        if residual > _MEAL_RESIDUAL_MIN:
            grams = round(residual / unit, 1)
            active.append((i, grams))
            if 1.0 <= grams <= 300.0:
                meals.append((i, grams))
    return meals


def seed_database(
    db: Session,
    force_minimal: bool = False,
    patient_pw: str | None = None,
    doctor_pw: str | None = None,
    manager_pw: str | None = None,
    predict: Optional[PredictFn] = None,
    staff_must_change_password: bool = True,
) -> List[str]:
    """
    Seed demo users, OhioT1DM patients, time series and interventions if the DB is empty.
    Idempotent: the check on existing_user prevents double inserts.
    Returns the codes of the patients created in this run (empty if the seed creates no data).
    Each patient has a CGM device, whose tokens are issued by the IAM.
    """
    try:
        return _seed_database_locked(
            db,
            force_minimal=force_minimal,
            patient_pw=patient_pw,
            doctor_pw=doctor_pw,
            manager_pw=manager_pw,
            predict=predict or call_ml_predict,
            staff_must_change_password=staff_must_change_password,
        )
    except IntegrityError:
        db.rollback()
        logger.info("Seed already run (IntegrityError: demo data already present).")
        return []


# Clinical interventions spread over 4 weeks for the Center Manager & Doctor charts:
# (patient index, doctor index, days ago, type, cause, notes, new carbohydrate limit).
SAMPLE_INTERVENTIONS = [
    (0, 0, 24, "diet_change", "patient_behavior", "Lowered the evening carbohydrate threshold after post-meal peaks.", 50.0),
    (1, 0, 21, "reminder", "patient_behavior", "Reminder to log meals on time, before eating.", None),
    (2, 0, 16, "reminder", "model_error", "Slight model overestimation during afternoon physical activity.", None),
    (3, 0, 12, "diet_change", "patient_behavior", "Breakfast carbohydrate cap set to 45 g.", 45.0),
    (6, 1, 18, "reminder", "model_error", "Systematic night-time deviation reported to the ML team.", None),
    (7, 1, 9, "diet_change", "patient_behavior", "Meal plan and split snacks confirmed.", 50.0),
    (10, 1, 4, "reminder", "patient_behavior", "Patient contacted about a post-dinner hyperglycemic episode.", None),
    (11, 1, 2, "reminder", "model_error", "Slight underestimation detected in the t+30m window.", None),
]


def _create_staff(db: Session, doctor_pw_hash: str, manager_pw_hash: str, must_change: bool) -> List[User]:
    """Center Manager and 2 Diabetologists (IAM without clinical PII; doctor details in doctor_profiles).

    Their passwords are printed once by `make seed-demo`, so they are changed at the first login."""
    manager = User(
        username="manager",
        password_hash=manager_pw_hash,
        role="manager",
        must_change_password=must_change,
    )
    doc_0 = User(
        username="dr.rossi",
        password_hash=doctor_pw_hash,
        role="doctor",
        must_change_password=must_change,
    )
    doc_1 = User(
        username="dr.bianchi",
        password_hash=doctor_pw_hash,
        role="doctor",
        must_change_password=must_change,
    )
    db.add_all([manager, doc_0, doc_1])
    db.flush()

    db.add_all([
        DoctorProfile(user_id=doc_0.id, full_name="Dr. Paolo Rossi", email="rossi@diabetes-saas.local"),
        DoctorProfile(user_id=doc_1.id, full_name="Dr. Marta Bianchi", email="bianchi@diabetes-saas.local"),
    ])
    db.flush()

    return [doc_0, doc_1]


def _create_demo_patient(
    db: Session, code: str, full_name: str, doctor: User, diet_limit: float, patient_pw_hash: str
) -> Patient:
    """Account, personal data and CGM device of the patient."""
    p_user = User(
        username=f"patient_{code}",
        password_hash=patient_pw_hash,
        role="patient",
        must_change_password=True,  # initial password assigned by the doctor: to be changed at first login
    )
    db.add(p_user)
    db.flush()

    patient = Patient(
        user_id=p_user.id,
        doctor_id=doctor.id,
        patient_code=code,
        full_name=full_name,
        email=f"patient_{code}@diabetes-saas.local",
        diet_carb_limit_g=diet_limit,
        target_min_mmol=3.9,
        target_max_mmol=10.0,
        consent_given_at=datetime.now(timezone.utc),
    )
    db.add(patient)
    db.flush()

    # The patient's CGM device: its tokens are issued by the IAM (python -m saas_app.device_cli).
    db.add(Device(patient_id=patient.id))

    return patient


def _replay_readings(patient_id: int, rows: List[dict], timestamps: List[datetime]) -> List[CgmReading]:
    readings: List[CgmReading] = []
    for r_i, row in enumerate(rows):
        g_val = float(row["G(t)"])
        ins_val = float(row.get("I(t)", 1.0))
        # I(t+1..t+6) profile of the same row, as the simulated device sends it.
        ins_next = [round(float(row.get(f"I(t+{k})", ins_val)), 3) for k in range(1, 7)]
        cho_val = float(row.get("CHO(t)", 0.0))

        ts = timestamps[r_i]

        readings.append(
            CgmReading(
                patient_id=patient_id,
                recorded_at=ts,
                glucose_mmol=round(g_val, 2),
                insulin_u=round(ins_val, 2),
                insulin_next_u=ins_next,
                cho_rate=round(cho_val, 4),
            )
        )

    return readings


def _synthetic_readings(patient_id: int, now: datetime) -> List[CgmReading]:
    """Deterministic synthetic fallback for test environments without CSVs."""
    readings: List[CgmReading] = []
    for step in range(20):
        ts = now - timedelta(minutes=5 * (19 - step))
        g_val = round(6.2 + 0.15 * (step % 5), 2)
        readings.append(
            CgmReading(
                patient_id=patient_id,
                recorded_at=ts,
                glucose_mmol=g_val,
                insulin_u=1.2,
                insulin_next_u=[1.2] * 6,
                cho_rate=0.0,
            )
        )
    return readings


def _seed_demo_meals(
    db: Session, patient: Patient, code: str, diet_limit: float,
    rows: List[dict], timestamps: List[datetime], predict: PredictFn,
) -> bool:
    """
    Demo meals: only the real meals of the dataset, with the forecast of the real
    model computed with the same exogenous vector used when the patient declares a meal.
    Returns False if the ML service does not answer: the seed goes on without more meals.
    """
    meals = detect_dataset_meals(rows)
    segments = _segment_ids(rows)
    for m_i, (r_i, carbs_g) in enumerate(meals):
        row = rows[r_i]
        previous = [
            (g, HOVORKA_STEP_MIN * (r_i - j))
            for j, g in meals[:m_i]
            if r_i - j > 0 and segments[j] == segments[r_i]
        ]
        insulin_profile = [float(row["I(t)"])] + [
            float(row[f"I(t+{k})"]) for k in range(1, FORECAST_STEPS + 1)
        ]
        exog = build_exogenous_vector(carbs_g, insulin_profile, previous)
        # Check: the rebuilt CHO profile must match the one of the row.
        cho_row = [float(row["CHO(t)"])] + [
            float(row[f"CHO(t+{k})"]) for k in range(1, FORECAST_STEPS + 1)
        ]
        if max(abs(a - b) for a, b in zip(exog[1::2], cho_row, strict=True)) > 0.05:
            logger.info("Meal of row %d (patient %s) discarded: CHO profile cannot be rebuilt.", r_i, code)
            continue
        glucose_history = [float(row[c]) for c in _G_HIST]
        try:
            ml = predict(code, glucose_history, exog)
        except MlServiceUnavailableError:
            logger.warning(
                "ML service unreachable: the seed goes on without demo meals "
                "(no made-up forecast)."
            )
            return False
        risk_cls, outcome_code, outcome_msg, doc_flag = map_prediction_to_outcome(
            forecast_mmol=ml.forecasted_glucose_mmol_l,
            carbs_g=carbs_g,
            diet_limit_g=diet_limit,
            target_min_mmol=patient.target_min_mmol,
            target_max_mmol=patient.target_max_mmol,
        )
        db.add(
            MealPrediction(
                patient_id=patient.id,
                declared_at=timestamps[r_i],
                carbs_g=carbs_g,
                current_glucose_mmol=round(float(row["G(t)"]), 2),
                forecasted_glucose_mmol=ml.forecasted_glucose_mmol_l,
                # Real measured value at +30 min (same dataset row).
                actual_glucose_30m_mmol=round(float(row["G(t+6)"]), 2),
                risk_class=risk_cls,
                outcome_code=outcome_code,
                outcome_message=outcome_msg,
                doctor_flag=doc_flag,
                model_version=ml.model_version,
            )
        )
    return True


def _seed_sample_interventions(
    db: Session, patients: List[Patient], doctors: List[User], now: datetime
) -> None:
    for p_idx, d_idx, days_ago, itype, cause, notes, new_limit in SAMPLE_INTERVENTIONS:
        if p_idx < len(patients):
            db.add(
                Intervention(
                    patient_id=patients[p_idx].id,
                    doctor_id=doctors[d_idx].id,
                    created_at=now - timedelta(days=days_ago),
                    intervention_type=itype,
                    cause=cause,
                    notes=notes,
                    new_diet_carb_limit_g=new_limit,
                )
            )


def _seed_database_locked(
    db: Session,
    force_minimal: bool = False,
    patient_pw: str | None = None,
    doctor_pw: str | None = None,
    manager_pw: str | None = None,
    predict: PredictFn = call_ml_predict,
    staff_must_change_password: bool = True,
) -> List[str]:
    # The SLA monitor test accounts do not count: the center is still empty.
    existing_user = db.execute(select(User.id).where(User.is_test_account.is_(False)).limit(1)).first()
    if existing_user is not None:
        return []

    if not patient_pw or not doctor_pw or not manager_pw:
        raise ValueError("The demo seed requires explicit passwords for patients, doctors and managers.")

    raw_now = datetime.now(timezone.utc)
    now = raw_now.replace(minute=(raw_now.minute // 5) * 5, second=0, microsecond=0)
    patient_pw_hash = hash_password(patient_pw)
    doctor_pw_hash = hash_password(doctor_pw)
    manager_pw_hash = hash_password(manager_pw)

    doctors = _create_staff(db, doctor_pw_hash, manager_pw_hash, staff_must_change_password)
    # The dataset is not in the image; it comes from a read-only mounted
    # volume (k8s/seed-demo-job.yaml). If the folder is missing, the seed
    # still creates the demo accounts, but without time series.
    data_dir = Path(saas_settings.DATASET_DIR)
    if not data_dir.is_dir():
        logger.warning(
            "OhioT1DM dataset not found in '%s': the demo patients will be created without time series. "
            "Mount the folder as a volume and set DATASET_DIR (see k8s/seed-demo-job.yaml).",
            data_dir,
        )
    # The whole replay part (about 4 days per patient, one reading every 5 minutes):
    # it is also the only data from which retraining can build new windows for the Champion.
    max_rows = 30 if force_minimal else 5000

    created_patients: List[Patient] = []
    # The forecasts of the demo meals come only from the real model. If the ML service does not
    # answer, the seed goes on without meals: no forecast is made up.
    ml_available = True

    for code, full_name, doc_idx, diet_limit in DEMO_PATIENTS:
        patient = _create_demo_patient(db, code, full_name, doctors[doc_idx], diet_limit, patient_pw_hash)
        created_patients.append(patient)

        rows = _load_patient_csv_rows(data_dir, code, max_rows=max_rows)
        if rows:
            timestamps = replay_timestamps(rows, now)
            db.add_all(_replay_readings(patient.id, rows, timestamps))
            if ml_available:
                ml_available = _seed_demo_meals(db, patient, code, diet_limit, rows, timestamps, predict)
        else:
            # No meals in the fallback: without the dataset there are no real meals to replay.
            db.add_all(_synthetic_readings(patient.id, now))

    db.flush()

    _seed_sample_interventions(db, created_patients, doctors, now)

    db.commit()
    # The manager aggregate view is materialised: it must be refreshed after loading,
    # otherwise it stays empty until the first run of the aggregation job (every 15 minutes).
    repo.refresh_manager_views(db)
    db.commit()
    logger.info(f"[✓] Initial seed completed: {len(created_patients)} OhioT1DM patients loaded.")
    return [p.patient_code for p in created_patients]
