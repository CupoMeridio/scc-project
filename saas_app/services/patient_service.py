"""
FILE: saas_app/services/patient_service.py
PURPOSE: Domain logic of the Patient Service (UC02, UC03, RF03-RF08, RNF07).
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

# Carbohydrates of the last hours beyond the model's range: no forecast, and the meal
# is not recorded (the patient sees it and can declare it again or contact the doctor).
_CARB_LOAD_OUT_OF_RANGE_DETAIL = {
    "code": "CARB_LOAD_OUT_OF_RANGE",
    "message": (
        "The carbohydrates declared in the last hours exceed the range in which the forecasting "
        "model is reliable: no forecast for this meal. Measure your glucose "
        "with your usual method and contact your doctor if needed."
    ),
}

_NO_RECENT_DATA_OUTCOME = (
    "NO_RECENT_DATA",
    "Sensor data not recent: measure your glucose with your usual method "
    "and contact your doctor if needed.",
)


def _require_patient_profile(db: Session, user: Principal) -> repo.PatientProfile:
    patient = repo.get_own_patient_profile(db, user.id)
    if patient is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient profile not found.")
    if not patient.has_consent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Consent withdrawn: the data is no longer processed and will be deleted.",
        )
    return patient


def _build_cgm_window(db: Session, patient_id: int) -> Optional[Tuple[list[float], list[float]]]:
    """
    Validate and prepare the window of 13 consecutive CGM samples (5 min step).
    Returns (values, insulin_profile) if valid, None if the data is missing,
    too old, not consecutive or with gaps.
    """
    recent = repo.get_recent_cgm_readings(db, patient_id, limit=13)
    if len(recent) < 13:
        return None

    now = datetime.now(timezone.utc)
    max_age = timedelta(minutes=saas_settings.CGM_MAX_AGE_MINUTES)
    step = timedelta(minutes=saas_settings.CGM_STEP_MINUTES)
    tol = timedelta(minutes=saas_settings.CGM_STEP_TOLERANCE_MINUTES)

    # The last (most recent) reading must be neither in the future nor too old
    last = recent[-1]
    last_dt = last.recorded_at
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    if last_dt > now + tol:
        return None
    if last_dt < now - max_age:
        return None

    # Consecutiveness check: each sample must be ~step away from the next one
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
    # Insulin profile [I(t), I(t+1..t+6)] sent by the device with the latest
    # reading (simulated from the same CSV row as G(t)).
    insulin_profile = [last.insulin_u] + list(last.insulin_next_u)
    return values, insulin_profile


def _cgm_points(
    readings: Sequence[CgmReading], range_name: Literal["week", "month", "year"]
) -> List[CgmPoint]:
    """Build the CGM points; month/year are aggregated on the server side.

    Without aggregation, `range=year` would return up to ~105,000 points per
    patient. Hourly (month) and daily (year) averages keep the shape
    of the series with a manageable payload.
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
        # Aggregated point (bucket average), not a reading: explicit construction.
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
        doctor_name=doctor_name or "Assigned diabetologist",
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
    Meals declared in the last hours as (carbs_g, minutes elapsed): their absorption
    tail adds to the CHO profile of the new meal, as in the training dataset.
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
    patient: repo.PatientProfile,
    payload: MealDeclareRequest,
) -> Tuple[list[float], list[float]]:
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
    return glucose_history, exog


class _NoRecentDataError(Exception):
    """Signal that the CGM data is missing, too old or not consecutive."""


class _CarbLoadOutOfRangeError(Exception):
    """Signal that the CHO profile exceeds the range accepted by the model."""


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
    # Single atomic transaction: meal + audit commit together
    db.commit()
    db.refresh(meal_record)
    return meal_record


def _mg_dl(mmol: Optional[float]) -> Optional[float]:
    return round(mmol_to_mgdl(mmol), 1) if mmol is not None else None


def _meal_response(meal: MealPrediction, patient: repo.PatientProfile) -> MealDeclareResponse:
    """Response built from the stored meal: with or without a forecast the fields are the same."""
    return MealDeclareResponse(
        meal_id=meal.id,
        declared_at=meal.declared_at,
        carbs_g=meal.carbs_g,
        diet_carb_limit_g=patient.diet_carb_limit_g,
        current_glucose_mmol_l=meal.current_glucose_mmol,
        current_glucose_mg_dl=_mg_dl(meal.current_glucose_mmol),
        forecasted_glucose_mmol_l=meal.forecasted_glucose_mmol,
        forecasted_glucose_mg_dl=_mg_dl(meal.forecasted_glucose_mmol),
        risk_class=meal.risk_class,
        outcome_code=meal.outcome_code,
        outcome_message=meal.outcome_message,
        doctor_flag=meal.doctor_flag,
        model_version=meal.model_version,
    )


def declare_meal(
    db: Session,
    current_user: Principal,
    payload: MealDeclareRequest,
    request: Request,
) -> MealDeclareResponse:
    request_id = request_id_of(request)
    patient = _require_patient_profile(db, current_user)

    try:
        glucose_history, exog = _prepare_meal_inputs(db, patient, payload)
    except _CarbLoadOutOfRangeError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_CARB_LOAD_OUT_OF_RANGE_DETAIL,
        ) from None
    except _NoRecentDataError:
        outcome_code, outcome_msg = _NO_RECENT_DATA_OUTCOME
        # No sensor data: the meal is stored with null values (not 0.0) and a
        # null risk class, so no statistic counts them as real (N5).
        # No flag to the doctor: RF07 requires it only for forecast hyper- and hypoglycemia,
        # and here there is no forecast.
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
        return _meal_response(meal_record, patient)

    # The reads are done: ending the read-only transaction returns the PostgreSQL connection to
    # the pool while the prediction service answers, and the session takes one again to store
    # the meal. Otherwise every meal in progress holds a connection for the whole call, and under
    # load the requests (and the readiness check) wait for the pool.
    db.rollback()
    try:
        ml_resp = call_ml_predict(patient.patient_code, glucose_history, exog)
    except MlServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ML prediction service temporarily unavailable.",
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

    return _meal_response(meal_record, patient)
