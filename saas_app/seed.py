"""
FILE: saas_app/seed.py
RUOLO: Popolamento iniziale idempotente del database (account demo RBAC e serie reali OhioT1DM).
"""

import csv
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.dataset_split import ohio_csv_path, replay_rows
from saas_app import repositories as repo
from saas_app.auth import generate_device_key, hash_device_key, hash_password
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
# Residuo minimo di CHO(t+1) che indica un nuovo pasto: circa 0.5 g di carboidrati.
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
    Legge al massimo `max_rows` righe dalla sola parte di replay del CSV di testing
    (common/dataset_split.py): la parte held-out non entra mai nel cluster.
    """
    try:
        csv_path = ohio_csv_path(data_dir, patient_code, "testing")
    except FileNotFoundError:
        return []
    with open(csv_path, "r", encoding="utf-8") as f:
        rows = replay_rows(list(csv.DictReader(f)))
    return rows[:max_rows]


def _is_continuous(prev: dict, row: dict) -> bool:
    """Due righe del CSV sono consecutive (5 min) se le finestre si sovrappongono esattamente."""
    return (
        abs(float(row["G(t-1)"]) - float(prev["G(t)"])) < 1e-4
        and abs(float(row["CHO(t)"]) - float(prev["CHO(t+1)"])) < 1e-4
    )


def _segment_ids(rows: List[dict]) -> List[int]:
    """Numera i tratti di righe consecutive: un buco del sensore apre un nuovo tratto."""
    ids: List[int] = []
    for i, row in enumerate(rows):
        ids.append(0 if i == 0 else ids[-1] + (0 if _is_continuous(rows[i - 1], row) else 1))
    return ids


# Pausa inserita nel tempo dove il CSV ha un buco del sensore: abbastanza lunga perché
# il retraining (tolleranza 65 s sul passo di 5 min) non costruisca finestre a cavallo.
_SEGMENT_GAP_MIN = 30


def replay_timestamps(rows: List[dict], now: datetime) -> List[datetime]:
    """
    Orari delle righe di replay: una lettura ogni 5 minuti, l'ultima a `now`, come un
    sensore che ha trasmesso fino a adesso. Dove due righe del CSV non sono consecutive
    (buco del sensore nel dataset) si lascia un buco anche nel tempo, così la serie nel
    database ha la stessa continuità del dataset e il retraining può usarla tutta.
    """
    segments = _segment_ids(rows)
    out: List[datetime] = [now] * len(rows)
    for i in range(len(rows) - 2, -1, -1):
        step = 5 + (_SEGMENT_GAP_MIN if segments[i] != segments[i + 1] else 0)
        out[i] = out[i + 1] - timedelta(minutes=step)
    return out


def detect_dataset_meals(rows: List[dict]) -> List[Tuple[int, float]]:
    """
    Ricava i pasti reali dal CSV OhioT1DM: ritorna (indice riga, grammi) con il pasto
    all'istante t della riga, nella stessa convenzione di `build_exogenous_vector`.

    Le colonne CHO sono la somma dei profili di Hovorka dei pasti (vedi clinical.py), quindi
    un nuovo pasto è il residuo di CHO(t+1) non spiegato dai pasti già trovati, e i grammi
    sono residuo / profilo di 1 g dopo 5 minuti. Si parte solo da una riga con CHO(t) = 0
    (nessun pasto precedente ignoto) e si riparte da capo a ogni buco della serie.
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
) -> Dict[str, str]:
    """
    Popola utenti demo, pazienti OhioT1DM, serie storiche e interventi se il DB è vuoto.
    Idempotente: il controllo su existing_user previene doppi inserimenti.
    Ritorna le chiavi dispositivo in chiaro generate in questo run (username -> chiave),
    da mostrare una sola volta. Se il seed non crea dati, ritorna un dizionario vuoto.
    """
    try:
        return _seed_database_locked(
            db,
            force_minimal=force_minimal,
            patient_pw=patient_pw,
            doctor_pw=doctor_pw,
            manager_pw=manager_pw,
            predict=predict or call_ml_predict,
        )
    except IntegrityError:
        db.rollback()
        logger.info("Seed già eseguito (IntegrityError: dati demo già presenti).")
        return {}


# Interventi clinici distribuiti su 4 settimane per grafici Center Manager & Doctor:
# (indice paziente, indice medico, giorni fa, tipo, causa, note, nuovo limite carboidrati).
SAMPLE_INTERVENTIONS = [
    (0, 0, 24, "diet_change", "patient_behavior", "Ridotta soglia carboidrati serali dopo picchi post-prandiali.", 50.0),
    (1, 0, 21, "reminder", "patient_behavior", "Promemoria registrazione puntuale dei pasti prima dell'assunzione.", None),
    (2, 0, 16, "reminder", "model_error", "Sovrastima lieve del modello durante attività fisica pomeridiana.", None),
    (3, 0, 12, "diet_change", "patient_behavior", "Adeguato tetto carboidrati a 45 g per colazione.", 45.0),
    (6, 1, 18, "reminder", "model_error", "Segnalato scostamento sistematico in fase notturna al team ML.", None),
    (7, 1, 9, "diet_change", "patient_behavior", "Confermato piano alimentare e frazionamento spuntini.", 50.0),
    (10, 1, 4, "reminder", "patient_behavior", "Contattato paziente per episodio iperglicemico post-cena.", None),
    (11, 1, 2, "reminder", "model_error", "Sottostima lieve rilevata nella finestra t+30m.", None),
]


def _create_staff(db: Session, doctor_pw_hash: str, manager_pw_hash: str) -> List[User]:
    """Center Manager e 2 Diabetologi (IAM senza PII clinica; anagrafica medici in doctor_profiles)."""
    manager = User(
        username="manager",
        password_hash=manager_pw_hash,
        role="manager",
    )
    doc_0 = User(
        username="dr.rossi",
        password_hash=doctor_pw_hash,
        role="doctor",
    )
    doc_1 = User(
        username="dr.bianchi",
        password_hash=doctor_pw_hash,
        role="doctor",
    )
    db.add_all([manager, doc_0, doc_1])
    db.flush()

    db.add_all([
        DoctorProfile(user_id=doc_0.id, full_name="Dr. Paolo Rossi", email="rossi@diabetes-saas.local"),
        DoctorProfile(user_id=doc_1.id, full_name="Dr.ssa Marta Bianchi", email="bianchi@diabetes-saas.local"),
    ])
    db.flush()

    return [doc_0, doc_1]


def _create_demo_patient(
    db: Session, code: str, full_name: str, doctor: User, diet_limit: float, patient_pw_hash: str
) -> Tuple[Patient, str]:
    """Account, anagrafica e dispositivo CGM del paziente; ritorna il paziente e la chiave in chiaro."""
    p_user = User(
        username=f"patient_{code}",
        password_hash=patient_pw_hash,
        role="patient",
        must_change_password=True,  # password iniziale assegnata dal medico: da cambiare al primo accesso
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

    # Crea un device CGM per il paziente: chiave casuale, nel DB solo l'hash (N1, regola 17).
    # La chiave in chiaro viene mostrata una sola volta (device-keys) e non è derivabile.
    device_key = generate_device_key()
    db.add(Device(
        patient_id=patient.id,
        key_hash=hash_device_key(device_key),
    ))

    return patient, device_key


def _replay_readings(patient_id: int, rows: List[dict], timestamps: List[datetime]) -> List[CgmReading]:
    readings: List[CgmReading] = []
    for r_i, row in enumerate(rows):
        g_val = float(row["G(t)"])
        ins_val = float(row.get("I(t)", 1.0))
        # Profilo I(t+1..t+6) della stessa riga, come lo comunica il dispositivo simulato.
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
    """Fallback sintetico deterministico per ambienti di test senza CSV."""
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
    Pasti dimostrativi: solo i pasti reali del dataset, con la previsione del modello
    vero calcolata con lo stesso vettore esogeno usato quando il paziente dichiara un pasto.
    Ritorna False se il servizio ML non risponde: il seed prosegue senza altri pasti.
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
        # Controllo: il profilo CHO ricostruito deve coincidere con quello della riga.
        cho_row = [float(row["CHO(t)"])] + [
            float(row[f"CHO(t+{k})"]) for k in range(1, FORECAST_STEPS + 1)
        ]
        if max(abs(a - b) for a, b in zip(exog[1::2], cho_row, strict=True)) > 0.05:
            logger.info("Pasto della riga %d (paziente %s) scartato: profilo CHO non ricostruibile.", r_i, code)
            continue
        glucose_history = [float(row[c]) for c in _G_HIST]
        try:
            ml = predict(code, glucose_history, exog)
        except MlServiceUnavailableError:
            logger.warning(
                "Servizio ML non raggiungibile: il seed prosegue senza pasti dimostrativi "
                "(nessuna previsione inventata)."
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
                # Valore misurato reale a +30 min (stessa riga del dataset).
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
) -> Dict[str, str]:
    # Gli account di test dell'SLA monitor non contano: il centro è ancora vuoto.
    existing_user = db.execute(select(User.id).where(User.is_test_account.is_(False)).limit(1)).first()
    if existing_user is not None:
        return {}

    if not patient_pw or not doctor_pw or not manager_pw:
        raise ValueError("Il seed demo richiede password esplicite per pazienti, medici e manager.")

    raw_now = datetime.now(timezone.utc)
    now = raw_now.replace(minute=(raw_now.minute // 5) * 5, second=0, microsecond=0)
    patient_pw_hash = hash_password(patient_pw)
    doctor_pw_hash = hash_password(doctor_pw)
    manager_pw_hash = hash_password(manager_pw)

    doctors = _create_staff(db, doctor_pw_hash, manager_pw_hash)
    # Il dataset non è nell'immagine; arriva da un volume montato
    # in sola lettura (k8s/seed-demo-job.yaml). Se la cartella manca, il seed
    # crea comunque gli account demo ma senza serie storiche.
    data_dir = Path(saas_settings.DATASET_DIR)
    if not data_dir.is_dir():
        logger.warning(
            "Dataset OhioT1DM non trovato in '%s': i pazienti demo saranno creati senza serie storiche. "
            "Montare la cartella come volume e impostare DATASET_DIR (vedi k8s/seed-demo-job.yaml).",
            data_dir,
        )
    # Tutta la parte di replay (circa 4 giorni per paziente, una lettura ogni 5 minuti):
    # è anche l'unico dato da cui il retraining può costruire finestre nuove per il Champion.
    max_rows = 30 if force_minimal else 5000

    created_patients: List[Patient] = []
    device_keys: Dict[str, str] = {}
    # Le previsioni dei pasti demo arrivano solo dal modello vero. Se il servizio ML non
    # risponde, il seed prosegue senza pasti: nessuna previsione viene inventata.
    ml_available = True

    for code, full_name, doc_idx, diet_limit in DEMO_PATIENTS:
        patient, device_key = _create_demo_patient(db, code, full_name, doctors[doc_idx], diet_limit, patient_pw_hash)
        created_patients.append(patient)
        device_keys[f"patient_{code}"] = device_key

        rows = _load_patient_csv_rows(data_dir, code, max_rows=max_rows)
        if rows:
            timestamps = replay_timestamps(rows, now)
            db.add_all(_replay_readings(patient.id, rows, timestamps))
            if ml_available:
                ml_available = _seed_demo_meals(db, patient, code, diet_limit, rows, timestamps, predict)
        else:
            # Nessun pasto nel fallback: senza dataset non ci sono pasti reali da riprodurre.
            db.add_all(_synthetic_readings(patient.id, now))

    db.flush()

    _seed_sample_interventions(db, created_patients, doctors, now)

    db.commit()
    # La vista aggregata del manager è materializzata: va rigenerata dopo il caricamento,
    # altrimenti resta vuota fino al primo giro del job di aggregazione (ogni 15 minuti).
    repo.refresh_manager_views(db)
    db.commit()
    logger.info(f"[✓] Seed iniziale completato: {len(created_patients)} pazienti OhioT1DM caricati.")
    return device_keys
