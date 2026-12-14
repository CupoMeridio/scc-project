"""
FILE: saas_app/services/doctor_service.py
RUOLO: Logica di dominio del Servizio Diabetologo (UC04-UC07, RF09-RF15, RF21, RNF08).
"""

from datetime import datetime, timezone
from typing import List, Literal, Optional, Tuple

from fastapi import HTTPException, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import Principal, add_audit_event, generate_temporary_password, hash_password
from saas_app.clinical import range_cutoff
from saas_app.config import saas_settings
from saas_app.db import SessionLocal
from saas_app.iam_client import (
    activate_patient_account_via_iam,
    new_provision_key,
    provision_patient_account_via_iam,
)
from saas_app.models import Intervention, MealPrediction, Patient, User
from saas_app.trends import analyze_trends
from saas_app.schemas import (
    CgmPoint,
    CreateInterventionRequest,
    DeviationItem,
    DoctorPatientDetailResponse,
    DoctorPatientItem,
    InterventionItem,
    MealHistoryItem,
    PatientTrendSummary,
    RegisterPatientRequest,
    RegisterPatientResponse,
    ReviewFlagsRequest,
    ReviewFlagsResponse,
    TrendItem,
    UpdateDietRequest,
)


def _require_assigned_patient(db: Session, doctor_user: Principal, patient_id: int, request_id: str = "unknown") -> Patient:
    patient = repo.get_patient_by_id(db, patient_id)
    if patient is None or patient.doctor_id != doctor_user.id:
        # Non rivelare l'esistenza del paziente: 404 sia per inesistente che per non assegnato.
        # Registra l'accesso negato in transazione separata (l'HTTPException fa rollback).
        with SessionLocal() as audit_db:
            add_audit_event(
                audit_db, doctor_user, "DOCTOR_ACCESS_DENIED", request_id,
                patient.id if patient else patient_id,
            )
            audit_db.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Paziente non trovato.",
        )
    return patient


def _compute_triage_status(
    pending_flags: int,
    latest_meal: Optional[MealPrediction],
) -> Tuple[Literal["green", "orange", "red"], str]:
    """
    Stato del paziente nella tabella del medico (RF09), calcolato solo sui flag non ancora
    visti: un flag già rivisto non tiene il paziente in rosso.
    """
    if pending_flags > 0:
        noun = "segnalazione" if pending_flags == 1 else "segnalazioni"
        return "red", f"{pending_flags} {noun} di rischio (ipo/iperglicemia) da rivedere"
    if latest_meal is not None and latest_meal.outcome_code == "PROCEED_WITH_WARNING":
        return "orange", "Carboidrati sopra dieta o valori borderline"
    if latest_meal is not None and latest_meal.outcome_code == "NO_RECENT_DATA":
        return "orange", "Ultimo pasto senza dati recenti del sensore"
    return "green", "Nessuna segnalazione da rivedere"


def list_patients(db: Session, current_user: Principal, request: Request) -> List[DoctorPatientItem]:
    request_id = getattr(request.state, "request_id", "unknown")
    patients = repo.list_patients_for_doctor(db, current_user.id)
    patient_ids = [p.id for p in patients]

    # Query batch (una per tipo di dato) sul solo database clinico (zero chiamate IAM).
    latest_cgm = repo.get_latest_cgm_readings_for_patients(db, patient_ids)
    latest_meals = repo.get_latest_meals_for_patients(db, patient_ids)
    flags = repo.count_flags_by_patient(db, patient_ids)

    items: List[DoctorPatientItem] = []
    for p in patients:
        cgm = latest_cgm.get(p.id)
        meal = latest_meals.get(p.id)
        flags_count = flags.get(p.id, 0)
        color, summary = _compute_triage_status(flags_count, meal)

        items.append(
            DoctorPatientItem(
                patient_id=p.id,
                patient_code=p.patient_code,
                full_name=p.full_name,
                diet_carb_limit_g=p.diet_carb_limit_g,
                latest_glucose_mmol=cgm.glucose_mmol if cgm else None,
                latest_outcome=meal.outcome_code if meal else None,
                active_flags_count=flags_count,
                status_color=color,
                status_summary=summary,
                consent_withdrawn=p.consent_withdrawn_at is not None,
            )
        )

    add_audit_event(db, current_user, "DOCTOR_LIST_PATIENTS", request_id)
    db.commit()
    return items


def get_patient_detail(
    db: Session,
    current_user: Principal,
    patient_id: int,
    range_name: Literal["week", "month", "year"],
    request: Request,
) -> DoctorPatientDetailResponse:
    request_id = getattr(request.state, "request_id", "unknown")
    patient = _require_assigned_patient(db, current_user, patient_id, request_id)

    cutoff = range_cutoff(range_name)
    readings = repo.get_cgm_readings_since(db, patient.id, cutoff)
    meals = repo.get_meals_since(db, patient.id, cutoff)
    interventions = repo.list_interventions_for_patient(db, patient.id)
    pending_flags = repo.list_pending_flags(db, patient.id)

    # I pasti senza dati del sensore (NO_RECENT_DATA) non hanno una previsione reale
    # e restano fuori dal calcolo del bias del modello (N5).
    errors = [
        (m.forecasted_glucose_mmol - m.actual_glucose_30m_mmol)
        for m in meals
        if m.actual_glucose_30m_mmol is not None
        and m.forecasted_glucose_mmol is not None
        and m.outcome_code != "NO_RECENT_DATA"
    ]
    mean_err = sum(errors) / len(errors) if errors else None
    if mean_err is None:
        # Nessuna coppia previsione/reale ancora disponibile (P9): non si dichiara
        # che il modello è allineato senza prove.
        bias_label = "Dati insufficienti per valutare il modello"
    elif mean_err > 0.35:
        bias_label = "Il modello tende a sovrastimare leggermente la glicemia"
    elif mean_err < -0.35:
        bias_label = "Il modello tende a sottostimare leggermente la glicemia"
    else:
        bias_label = "Previsioni allineate ai valori misurati"

    analysis = analyze_trends(
        meals, patient.diet_carb_limit_g, patient.target_min_mmol, patient.target_max_mmol
    )
    days_span = {"week": 7.0, "month": 30.0, "year": 365.0}[range_name]
    regularity = len(meals) / days_span
    flagged = sum(1 for m in meals if m.doctor_flag)

    add_audit_event(db, current_user, f"DOCTOR_VIEW_PATIENT_{range_name.upper()}", request_id, patient.id)
    db.commit()

    return DoctorPatientDetailResponse(
        patient_id=patient.id,
        patient_code=patient.patient_code,
        full_name=patient.full_name,
        email=patient.email,
        diet_carb_limit_g=patient.diet_carb_limit_g,
        target_min_mmol=patient.target_min_mmol,
        target_max_mmol=patient.target_max_mmol,
        range=range_name,
        readings=[CgmPoint.model_validate(r) for r in readings],
        meals=[MealHistoryItem.model_validate(m) for m in meals],
        pending_flags=[MealHistoryItem.model_validate(m) for m in pending_flags],
        deviations=[DeviationItem.model_validate(d) for d in analysis.deviations],
        interventions=[
            InterventionItem(
                id=iv.id,
                created_at=iv.created_at,
                intervention_type=iv.intervention_type,
                cause=iv.cause,
                notes=iv.notes,
                new_diet_carb_limit_g=iv.new_diet_carb_limit_g,
            )
            for iv in interventions
        ],
        trends=PatientTrendSummary(
            mean_prediction_error_mmol=round(mean_err, 2) if mean_err is not None else None,
            model_bias_label=bias_label,
            above_diet_meals_pct=analysis.above_diet_meals_pct,
            below_diet_meals_pct=analysis.below_diet_meals_pct,
            meal_regularity_per_day=round(regularity, 2),
            flagged_events_count=flagged,
            evaluated_predictions=len(analysis.deviations),
            significant_deviations_count=analysis.significant_deviations_count,
            overestimation_count=analysis.overestimation_count,
            underestimation_count=analysis.underestimation_count,
            isolated_episodes_count=analysis.isolated_episodes_count,
            clustered_episodes_count=analysis.clustered_episodes_count,
            detected_trends=[TrendItem.model_validate(t) for t in analysis.detected],
        ),
    )


def review_flags(
    db: Session,
    current_user: Principal,
    patient_id: int,
    payload: ReviewFlagsRequest,
    request: Request,
) -> ReviewFlagsResponse:
    """Il medico segna come visti i flag del paziente nella revisione periodica (RF09)."""
    request_id = getattr(request.state, "request_id", "unknown")
    patient = _require_assigned_patient(db, current_user, patient_id, request_id)
    reviewed = repo.mark_flags_reviewed(
        db, patient.id, datetime.now(timezone.utc), payload.meal_ids
    )
    add_audit_event(db, current_user, "DOCTOR_REVIEW_FLAGS", request_id, patient.id)
    # Revisione e audit committano insieme.
    db.commit()
    pending = repo.count_flags_by_patient(db, [patient.id]).get(patient.id, 0)
    return ReviewFlagsResponse(reviewed=reviewed, pending_flags_count=pending)


def register_patient(
    db: Session,
    current_user: Principal,
    payload: RegisterPatientRequest,
    request: Request,
) -> RegisterPatientResponse:
    request_id = getattr(request.state, "request_id", "unknown")
    # Creazione in due passi nella zona clinica (V1):
    # 1) provision pending su IAM (zero PII clinica); 2) commit DB clinico; 3) activate su IAM.
    use_iam_service = bool(saas_settings.IAM_INTERNAL_URL and saas_settings.SERVICE_MODE not in ("all", "iam"))
    provision_key = new_provision_key()
    if use_iam_service:
        new_user_id, temporary_password = provision_patient_account_via_iam(payload.username, provision_key)
    else:
        temporary_password = generate_temporary_password()
        new_user = User(
            username=payload.username,
            password_hash=hash_password(temporary_password),
            role="patient",
            must_change_password=True,
            status="active",
            provision_key=provision_key,
        )
        db.add(new_user)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Username, email o codice paziente già registrato.",
            ) from exc
        new_user_id = new_user.id

    new_patient = Patient(
        user_id=new_user_id,
        doctor_id=current_user.id,
        patient_code=payload.patient_code,
        full_name=payload.full_name,
        email=payload.email,
        diet_carb_limit_g=payload.diet_carb_limit_g,
        target_min_mmol=payload.target_min_mmol,
        target_max_mmol=payload.target_max_mmol,
        # Il medico conferma il consenso raccolto (consent_confirmed è obbligatorio e vero).
        consent_given_at=datetime.now(timezone.utc),
    )
    db.add(new_patient)
    try:
        db.flush()
        add_audit_event(db, current_user, "DOCTOR_REGISTER_PATIENT", request_id, new_patient.id)
        db.commit()
        db.refresh(new_patient)
    except IntegrityError as exc:
        db.rollback()
        # L'account IAM rimane nello stato non attivabile `pending` (nessun endpoint DELETE).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username, email o codice paziente già registrato.",
        ) from exc

    if use_iam_service:
        activate_patient_account_via_iam(new_user_id, provision_key)

    return RegisterPatientResponse(
        patient_id=new_patient.id,
        patient_code=new_patient.patient_code,
        full_name=new_patient.full_name,
        diet_carb_limit_g=new_patient.diet_carb_limit_g,
        latest_glucose_mmol=None,
        latest_outcome=None,
        active_flags_count=0,
        status_color="green",
        status_summary="Nuovo paziente registrato (in attesa di letture CGM)",
        temporary_password=temporary_password,
    )


def update_diet(
    db: Session,
    current_user: Principal,
    patient_id: int,
    payload: UpdateDietRequest,
    request: Request,
) -> dict:
    request_id = getattr(request.state, "request_id", "unknown")
    patient = _require_assigned_patient(db, current_user, patient_id, request_id)
    new_min = payload.target_min_mmol if payload.target_min_mmol is not None else patient.target_min_mmol
    new_max = payload.target_max_mmol if payload.target_max_mmol is not None else patient.target_max_mmol
    if new_min >= new_max:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="target_min_mmol deve essere inferiore a target_max_mmol.",
        )

    patient.diet_carb_limit_g = payload.diet_carb_limit_g
    patient.target_min_mmol = new_min
    patient.target_max_mmol = new_max
    add_audit_event(db, current_user, "DOCTOR_UPDATE_DIET", request_id, patient.id)
    db.commit()
    return {"status": "updated", "diet_carb_limit_g": patient.diet_carb_limit_g}


def withdraw_consent(db: Session, current_user: Principal, patient_id: int, request: Request) -> dict:
    """
    Il paziente revoca il consenso (lo comunica al centro, il medico lo registra). Da subito
    il worker scarta i suoi campioni e il servizio paziente non tratta più i suoi dati; entro
    un giorno il job di retention li cancella tutti, account compreso.
    """
    request_id = getattr(request.state, "request_id", "unknown")
    patient = _require_assigned_patient(db, current_user, patient_id, request_id)
    if patient.consent_withdrawn_at is None:
        patient.consent_withdrawn_at = datetime.now(timezone.utc)
        add_audit_event(db, current_user, "DOCTOR_RECORD_CONSENT_WITHDRAWAL", request_id, patient.id)
        db.commit()
    return {"status": "consent_withdrawn", "withdrawn_at": patient.consent_withdrawn_at.isoformat()}


def create_intervention(
    db: Session,
    current_user: Principal,
    patient_id: int,
    payload: CreateInterventionRequest,
    request: Request,
) -> InterventionItem:
    request_id = getattr(request.state, "request_id", "unknown")
    patient = _require_assigned_patient(db, current_user, patient_id, request_id)
    iv = Intervention(
        patient_id=patient.id,
        doctor_id=current_user.id,
        intervention_type=payload.intervention_type,
        cause=payload.cause,
        notes=payload.notes,
        new_diet_carb_limit_g=payload.new_diet_carb_limit_g,
    )
    if payload.intervention_type == "diet_change" and payload.new_diet_carb_limit_g is not None:
        patient.diet_carb_limit_g = payload.new_diet_carb_limit_g

    db.add(iv)
    add_audit_event(db, current_user, "DOCTOR_CREATE_INTERVENTION", request_id, patient.id)
    db.commit()
    db.refresh(iv)

    return InterventionItem(
        id=iv.id,
        created_at=iv.created_at,
        intervention_type=iv.intervention_type,
        cause=iv.cause,
        notes=iv.notes,
        new_diet_carb_limit_g=iv.new_diet_carb_limit_g,
    )
