"""
FILE: saas_app/services/patient_service.py
RUOLO: Logica di dominio del Servizio Paziente (UC02, UC03, RF03-RF08, RNF07).
"""

from datetime import datetime, timedelta, timezone
from typing import Any, List, Literal, Optional, Sequence, Tuple

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from common import mmol_to_mgdl
from saas_app import repositories as repo
from saas_app.auth import Principal, add_audit_event, request_id_of
from saas_app.clinical import (
    HOVORKA_MEMORY_MIN,
    build_exogenous_vector,
    carb_load_exceeds_model_range,
    map_prediction_to_outcome,
    range_cutoff,
)
from saas_app.config import saas_settings
from saas_app.ml_client import MlServiceUnavailableError, call_ml_predict
from saas_app.models import CgmReading, MealPrediction
from saas_app.schemas import (
    CgmPoint,
    MealDeclareRequest,
    MealDeclareResponse,
    MealHistoryItem,
    PatientHistoryResponse,
    PatientSummaryResponse,
)

# Carboidrati delle ultime ore oltre l'intervallo del modello: nessuna previsione, e il pasto
# non viene registrato (il paziente lo vede e può ridichiararlo o rivolgersi al medico).
_CARB_LOAD_OUT_OF_RANGE_DETAIL = {
    "code": "CARB_LOAD_OUT_OF_RANGE",
    "message": (
        "I carboidrati dichiarati nelle ultime ore superano l'intervallo in cui il modello "
        "di previsione è affidabile: nessuna previsione per questo pasto. Misura la glicemia "
        "con il metodo abituale e contatta il medico se necessario."
    ),
}

_NO_RECENT_DATA_OUTCOME = (
    "NO_RECENT_DATA",
    "Dati del sensore non recenti: misura la glicemia con il metodo abituale "
    "e contatta il medico se necessario.",
)


def _require_patient_profile(db: Session, user: Principal) -> repo.PatientProfile:
    patient = repo.get_own_patient_profile(db, user.id)
    if patient is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profilo paziente non trovato.")
    if not patient.has_consent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Consenso revocato: i dati non vengono più trattati e saranno cancellati.",
        )
    return patient


def _build_cgm_window(db: Session, patient_id: int) -> Optional[Tuple[list[float], list[float]]]:
    """
    Valida e prepara la finestra di 13 campioni CGM consecutivi (passo 5 min).
    Ritorna (values, insulin_profile) se valida, None se i dati sono mancanti,
    troppo vecchi, non consecutivi o con buchi.
    """
    recent = repo.get_recent_cgm_readings(db, patient_id, limit=13)
    if len(recent) < 13:
        return None

    now = datetime.now(timezone.utc)
    max_age = timedelta(minutes=saas_settings.CGM_MAX_AGE_MINUTES)
    step = timedelta(minutes=saas_settings.CGM_STEP_MINUTES)
    tol = timedelta(minutes=saas_settings.CGM_STEP_TOLERANCE_MINUTES)

    # L'ultima lettura (più recente) non deve essere nel futuro né troppo vecchia
    last = recent[-1]
    last_dt = last.recorded_at
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    if last_dt > now + tol:
        return None
    if last_dt < now - max_age:
        return None

    # Verifica consecutività: ogni campione deve distare ~step dal successivo
    for i in range(len(recent) - 1):
        curr_dt = recent[i].recorded_at
        next_dt = recent[i + 1].recorded_at
        if curr_dt.tzinfo is None:
            curr_dt = curr_dt.replace(tzinfo=timezone.utc)
        if next_dt.tzinfo is None:
            next_dt = next_dt.replace(tzinfo=timezone.utc)
        gap = next_dt - curr_dt
        if abs(gap - step) > tol:
            return None

    values = [r.glucose_mmol for r in recent]
    # Profilo di insulina [I(t), I(t+1..t+6)] comunicato dal dispositivo con l'ultima
    # lettura (simulato dalla stessa riga del CSV da cui arriva G(t)).
    insulin_profile = [last.insulin_u] + list(last.insulin_next_u)
    return values, insulin_profile


def _cgm_points(
    readings: Sequence[CgmReading], range_name: Literal["week", "month", "year"]
) -> List[CgmPoint]:
    """Costruisce i punti CGM; month/year sono aggregati lato server.

    Senza aggregazione, `range=year` restituirebbe fino a ~105.000 punti per
    paziente. Le medie orarie (month) e giornaliere (year) mantengono la forma
    della serie con un payload gestibile.
    """
    if range_name == "week":
        return [CgmPoint.model_validate(r) for r in readings]

    buckets: dict[datetime, dict[str, Any]] = {}
    for r in readings:
        ts = r.recorded_at.astimezone(timezone.utc)
        if range_name == "month":
            key = ts.replace(minute=0, second=0, microsecond=0)
        else:
            key = ts.replace(hour=0, minute=0, second=0, microsecond=0)
        bucket = buckets.setdefault(
            key, {"n": 0, "glucose": 0.0, "insulin": 0.0, "cho": 0.0}
        )
        bucket["n"] += 1
        bucket["glucose"] += r.glucose_mmol
        bucket["insulin"] += r.insulin_u
        bucket["cho"] += r.cho_rate

    points: List[CgmPoint] = []
    for key in sorted(buckets):
        b = buckets[key]
        # Punto aggregato (media del bucket), non una lettura: costruzione esplicita.
        points.append(
            CgmPoint(
                recorded_at=key,
                glucose_mmol=round(b["glucose"] / b["n"], 2),
                insulin_u=round(b["insulin"] / b["n"], 3),
                cho_rate=round(b["cho"] / b["n"], 4),
            )
        )
    return points


def get_summary(db: Session, current_user: Principal, request: Request) -> PatientSummaryResponse:
    request_id = request_id_of(request)
    patient = _require_patient_profile(db, current_user)
    doctor_name = repo.get_doctor_name(db, patient.doctor_id)
    latest = repo.get_latest_cgm_reading(db, patient.id)
    total_meals, flagged_count = repo.count_patient_meals_and_flags(db, patient.id)

    add_audit_event(db, current_user, "PATIENT_VIEW_SUMMARY", request_id, patient.id)
    db.commit()

    return PatientSummaryResponse(
        patient_code=patient.patient_code,
        doctor_name=doctor_name or "Diabetologo assegnato",
        diet_carb_limit_g=patient.diet_carb_limit_g,
        target_min_mmol=patient.target_min_mmol,
        target_max_mmol=patient.target_max_mmol,
        latest_glucose_mmol=latest.glucose_mmol if latest else None,
        latest_glucose_mg_dl=round(mmol_to_mgdl(latest.glucose_mmol), 1) if latest else None,
        latest_reading_at=latest.recorded_at if latest else None,
        total_meals_recorded=total_meals,
        flagged_events_count=flagged_count,
    )


def get_history(
    db: Session,
    current_user: Principal,
    range_name: Literal["week", "month", "year"],
    request: Request,
) -> PatientHistoryResponse:
    request_id = request_id_of(request)
    patient = _require_patient_profile(db, current_user)
    cutoff = range_cutoff(range_name)
    readings = repo.get_cgm_readings_since(db, patient.id, cutoff)
    meals = repo.get_meals_since(db, patient.id, cutoff)

    add_audit_event(db, current_user, f"PATIENT_VIEW_HISTORY_{range_name.upper()}", request_id, patient.id)
    db.commit()

    return PatientHistoryResponse(
        range=range_name,
        diet_carb_limit_g=patient.diet_carb_limit_g,
        readings=_cgm_points(readings, range_name),
        meals=[
            MealHistoryItem.model_validate(m)
            for m in meals
        ],
    )


def _previous_meals(db: Session, patient_id: int) -> list[Tuple[float, float]]:
    """
    Pasti dichiarati nelle ultime ore come (carbs_g, minuti trascorsi): la loro coda di
    assorbimento si somma al profilo CHO del nuovo pasto, come nel dataset di training.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=HOVORKA_MEMORY_MIN)
    meals = []
    for carbs_g, declared in repo.get_carb_meals_since(db, patient_id, cutoff):
        if declared.tzinfo is None:
            declared = declared.replace(tzinfo=timezone.utc)
        meals.append((carbs_g, (now - declared).total_seconds() / 60.0))
    return meals


def _prepare_meal_inputs(
    db: Session,
    current_user: Principal,
    payload: MealDeclareRequest,
) -> Tuple[repo.PatientProfile, list[float], list[float]]:
    patient = _require_patient_profile(db, current_user)
    cgm = _build_cgm_window(db, patient.id)
    if cgm is None:
        raise _NoRecentDataError()
    glucose_history, insulin_profile = cgm
    exog = build_exogenous_vector(
        carbs_g=payload.carbs_g,
        insulin_profile_u=insulin_profile,
        previous_meals=_previous_meals(db, patient.id),
    )
    if carb_load_exceeds_model_range(exog):
        raise _CarbLoadOutOfRangeError()
    return patient, glucose_history, exog


class _NoRecentDataError(Exception):
    """Segnala che i dati CGM sono mancanti, troppo vecchi o non consecutivi."""
    pass


class _CarbLoadOutOfRangeError(Exception):
    """Segnala che il profilo CHO supera l'intervallo accettato dal modello."""
    pass


def _save_meal_and_audit(
    db: Session,
    current_user: Principal,
    patient: repo.PatientProfile,
    payload: MealDeclareRequest,
    current_mmol: Optional[float],
    forecast_mmol: Optional[float],
    risk_class: Optional[int],
    outcome_code: str,
    outcome_msg: str,
    doctor_flag: bool,
    model_version: str,
    request_id: str,
) -> MealPrediction:
    meal_record = MealPrediction(
        patient_id=patient.id,
        carbs_g=payload.carbs_g,
        current_glucose_mmol=current_mmol,
        forecasted_glucose_mmol=forecast_mmol,
        risk_class=risk_class,
        outcome_code=outcome_code,
        outcome_message=outcome_msg,
        doctor_flag=doctor_flag,
        model_version=model_version,
    )
    db.add(meal_record)
    add_audit_event(db, current_user, "PATIENT_DECLARE_MEAL", request_id, patient.id)
    # Transazione atomica unica: pasto + audit committano insieme
    db.commit()
    db.refresh(meal_record)
    return meal_record


def declare_meal(
    db: Session,
    current_user: Principal,
    payload: MealDeclareRequest,
    request: Request,
) -> MealDeclareResponse:
    request_id = request_id_of(request)
    patient = _require_patient_profile(db, current_user)

    try:
        patient, glucose_history, exog = _prepare_meal_inputs(db, current_user, payload)
    except _CarbLoadOutOfRangeError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_CARB_LOAD_OUT_OF_RANGE_DETAIL,
        ) from None
    except _NoRecentDataError:
        outcome_code, outcome_msg = _NO_RECENT_DATA_OUTCOME
        # Nessun dato del sensore: si salva il pasto con valori nulli (non 0.0) e
        # classe di rischio nulla, così nessuna statistica li conta come reali (N5).
        # Nessun flag al medico: RF07 lo prevede solo per iper e ipoglicemia previste,
        # e qui non esiste una previsione.
        meal_record = _save_meal_and_audit(
            db,
            current_user,
            patient,
            payload,
            current_mmol=None,
            forecast_mmol=None,
            risk_class=None,
            outcome_code=outcome_code,
            outcome_msg=outcome_msg,
            doctor_flag=False,
            model_version="none",
            request_id=request_id,
        )
        return MealDeclareResponse(
            meal_id=meal_record.id,
            declared_at=meal_record.declared_at,
            carbs_g=meal_record.carbs_g,
            diet_carb_limit_g=patient.diet_carb_limit_g,
            current_glucose_mmol_l=None,
            current_glucose_mg_dl=None,
            forecasted_glucose_mmol_l=None,
            forecasted_glucose_mg_dl=None,
            risk_class=None,
            outcome_code=outcome_code,
            outcome_message=outcome_msg,
            doctor_flag=meal_record.doctor_flag,
            model_version="none",
        )

    try:
        ml_resp = call_ml_predict(patient.patient_code, glucose_history, exog)
    except MlServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Servizio di predizione ML temporaneamente non disponibile.",
        ) from exc

    forecast_mmol = ml_resp.forecasted_glucose_mmol_l
    current_mmol = ml_resp.current_glucose_mmol_l

    risk_class, outcome_code, outcome_msg, doctor_flag = map_prediction_to_outcome(
        forecast_mmol=forecast_mmol,
        carbs_g=payload.carbs_g,
        diet_limit_g=patient.diet_carb_limit_g,
        target_min_mmol=patient.target_min_mmol,
        target_max_mmol=patient.target_max_mmol,
    )

    meal_record = _save_meal_and_audit(
        db,
        current_user,
        patient,
        payload,
        current_mmol,
        forecast_mmol,
        risk_class,
        outcome_code,
        outcome_msg,
        doctor_flag,
        ml_resp.model_version,
        request_id,
    )

    return MealDeclareResponse(
        meal_id=meal_record.id,
        declared_at=meal_record.declared_at,
        carbs_g=meal_record.carbs_g,
        diet_carb_limit_g=patient.diet_carb_limit_g,
        current_glucose_mmol_l=current_mmol,
        current_glucose_mg_dl=round(mmol_to_mgdl(current_mmol), 1),
        forecasted_glucose_mmol_l=forecast_mmol,
        forecasted_glucose_mg_dl=round(mmol_to_mgdl(forecast_mmol), 1),
        risk_class=risk_class,
        outcome_code=outcome_code,
        outcome_message=outcome_msg,
        doctor_flag=doctor_flag,
        model_version=ml_resp.model_version,
    )
