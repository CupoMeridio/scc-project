"""
FILE: saas_app/repositories.py
PURPOSE: Data access layer (Repository pattern) isolating the SQLAlchemy queries from the routers.
"""

from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import desc, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from saas_app.config import saas_settings
from saas_app.models import (
    CgmReading,
    Device,
    DoctorProfile,
    Intervention,
    MealPrediction,
    Patient,
    RevokedToken,
    User,
    ensure_utc,
)


@dataclass(frozen=True)
class PatientRef:
    """
    Patient identifiers only. Ingest and worker have SELECT only on
    (id, patient_code) of `patients`: they cannot read name, email, diet or target,
    and never use the full ORM row, which would load them.
    """

    id: int
    patient_code: str


def get_user_by_username(db: Session, username: str) -> Optional[User]:
    return db.execute(select(User).where(User.username == username)).scalar_one_or_none()


def get_patient_code_by_user_id(db: Session, user_id: int) -> Optional[str]:
    return db.execute(select(Patient.patient_code).where(Patient.user_id == user_id)).scalar_one_or_none()


def get_doctor_name(db: Session, user_id: int) -> Optional[str]:
    """Only the doctor's name: the patient service does not read the other doctor data."""
    return db.execute(select(DoctorProfile.full_name).where(DoctorProfile.user_id == user_id)).scalar_one_or_none()


def get_patient_by_user_id(db: Session, user_id: int) -> Optional[Patient]:
    return db.execute(select(Patient).where(Patient.user_id == user_id)).scalar_one_or_none()


@dataclass(frozen=True)
class PatientProfile:
    """
    Patient profile for the patient service: without name and email, columns its database
    role cannot read (a compromised patient service cannot trace back identities).
    It is a read-only copy, not an ORM object: after a commit SQLAlchemy would reload
    the object with every column, including those denied to the role.
    """

    id: int
    user_id: int
    doctor_id: int
    patient_code: str
    diet_carb_limit_g: float
    target_min_mmol: float
    target_max_mmol: float
    consent_given_at: Optional[datetime]
    consent_withdrawn_at: Optional[datetime]

    has_consent = Patient.has_consent


_PROFILE_COLUMNS = tuple(getattr(Patient, f.name) for f in fields(PatientProfile))


def get_own_patient_profile(db: Session, user_id: int) -> Optional[PatientProfile]:
    row = db.execute(select(*_PROFILE_COLUMNS).where(Patient.user_id == user_id)).first()
    return PatientProfile(*row) if row is not None else None


def get_patient_by_id(db: Session, patient_id: int) -> Optional[Patient]:
    return db.execute(select(Patient).where(Patient.id == patient_id)).scalar_one_or_none()


def get_patient_by_code(db: Session, patient_code: str) -> Optional[Patient]:
    return db.execute(select(Patient).where(Patient.patient_code == patient_code)).scalar_one_or_none()


def get_latest_cgm_reading(db: Session, patient_id: int) -> Optional[CgmReading]:
    return db.execute(
        select(CgmReading)
        .where(CgmReading.patient_id == patient_id)
        .order_by(desc(CgmReading.recorded_at))
        .limit(1)
    ).scalar_one_or_none()


def get_recent_cgm_readings(db: Session, patient_id: int, limit: int = 13) -> List[CgmReading]:
    rows = db.execute(
        select(CgmReading)
        .where(CgmReading.patient_id == patient_id)
        .order_by(desc(CgmReading.recorded_at))
        .limit(limit)
    ).scalars().all()
    return list(reversed(rows))


def get_cgm_readings_since(db: Session, patient_id: int, cutoff: datetime) -> Sequence[CgmReading]:
    return db.execute(
        select(CgmReading)
        .where(CgmReading.patient_id == patient_id, CgmReading.recorded_at >= cutoff)
        .order_by(CgmReading.recorded_at.asc())
    ).scalars().all()


def get_meals_since(db: Session, patient_id: int, cutoff: datetime) -> Sequence[MealPrediction]:
    return db.execute(
        select(MealPrediction)
        .where(MealPrediction.patient_id == patient_id, MealPrediction.declared_at >= cutoff)
        .order_by(desc(MealPrediction.declared_at))
    ).scalars().all()


def get_carb_meals_since(db: Session, patient_id: int, cutoff: datetime) -> Sequence[Tuple[float, datetime]]:
    """
    (carbs_g, declared_at) of the meals with carbohydrates declared since `cutoff`: they only serve
    the absorption profile, so no ORM objects and no 0 g meals, which do not
    contribute.
    """
    return db.execute(
        select(MealPrediction.carbs_g, MealPrediction.declared_at).where(
            MealPrediction.patient_id == patient_id,
            MealPrediction.declared_at >= cutoff,
            MealPrediction.carbs_g > 0,
        )
    ).all()


def count_patient_meals_and_flags(db: Session, patient_id: int) -> Tuple[int, int]:
    total = db.execute(
        select(func.count(MealPrediction.id)).where(MealPrediction.patient_id == patient_id)
    ).scalar_one()
    flagged = db.execute(
        select(func.count(MealPrediction.id)).where(
            MealPrediction.patient_id == patient_id,
            MealPrediction.doctor_flag.is_(True),
        )
    ).scalar_one()
    return int(total or 0), int(flagged or 0)


def list_patients_for_doctor(db: Session, doctor_id: int) -> Sequence[Patient]:
    return db.execute(
        select(Patient).where(Patient.doctor_id == doctor_id).order_by(Patient.patient_code.asc())
    ).scalars().all()


def get_latest_cgm_readings_for_patients(db: Session, patient_ids: Sequence[int]) -> Dict[int, CgmReading]:
    """Latest CGM reading of several patients in a single query (max recorded_at per patient)."""
    ids = list(patient_ids)
    if not ids:
        return {}
    latest = (
        select(CgmReading.patient_id.label("patient_id"), func.max(CgmReading.recorded_at).label("max_ts"))
        .where(CgmReading.patient_id.in_(ids))
        .group_by(CgmReading.patient_id)
        .subquery()
    )
    rows = db.execute(
        select(CgmReading).join(
            latest,
            (CgmReading.patient_id == latest.c.patient_id) & (CgmReading.recorded_at == latest.c.max_ts),
        )
    ).scalars().all()
    return {r.patient_id: r for r in rows}


def get_latest_meals_for_patients(db: Session, patient_ids: Sequence[int]) -> Dict[int, MealPrediction]:
    """Latest meal of several patients in a single query (max declared_at per patient)."""
    ids = list(patient_ids)
    if not ids:
        return {}
    latest = (
        select(MealPrediction.patient_id.label("patient_id"), func.max(MealPrediction.declared_at).label("max_ts"))
        .where(MealPrediction.patient_id.in_(ids))
        .group_by(MealPrediction.patient_id)
        .subquery()
    )
    rows = db.execute(
        select(MealPrediction).join(
            latest,
            (MealPrediction.patient_id == latest.c.patient_id) & (MealPrediction.declared_at == latest.c.max_ts),
        )
    ).scalars().all()
    return {m.patient_id: m for m in rows}


def count_flags_by_patient(db: Session, patient_ids: Sequence[int]) -> Dict[int, int]:
    """Flags not yet seen by the doctor, per patient, in a single query (RF09)."""
    ids = list(patient_ids)
    if not ids:
        return {}
    rows = db.execute(
        select(MealPrediction.patient_id, func.count(MealPrediction.id))
        .where(
            MealPrediction.patient_id.in_(ids),
            MealPrediction.doctor_flag.is_(True),
            MealPrediction.flag_reviewed_at.is_(None),
        )
        .group_by(MealPrediction.patient_id)
    ).all()
    return {int(pid): int(cnt) for pid, cnt in rows}


def list_pending_flags(db: Session, patient_id: int) -> Sequence[MealPrediction]:
    """Meals with a flag not yet seen by the doctor, most recent first."""
    return db.execute(
        select(MealPrediction)
        .where(
            MealPrediction.patient_id == patient_id,
            MealPrediction.doctor_flag.is_(True),
            MealPrediction.flag_reviewed_at.is_(None),
        )
        .order_by(desc(MealPrediction.declared_at))
    ).scalars().all()


def mark_flags_reviewed(
    db: Session, patient_id: int, when: datetime, meal_ids: Optional[Sequence[int]] = None
) -> int:
    """
    Mark the patient's pending flags as seen (all of them, or only `meal_ids`).
    The filter on patient_id prevents touching meals of other patients.
    """
    stmt = (
        update(MealPrediction)
        .where(
            MealPrediction.patient_id == patient_id,
            MealPrediction.doctor_flag.is_(True),
            MealPrediction.flag_reviewed_at.is_(None),
        )
        .values(flag_reviewed_at=when)
    )
    if meal_ids is not None:
        stmt = stmt.where(MealPrediction.id.in_(list(meal_ids)))
    return int(db.execute(stmt).rowcount or 0)


def list_interventions_for_patient(db: Session, patient_id: int) -> Sequence[Intervention]:
    return db.execute(
        select(Intervention)
        .where(Intervention.patient_id == patient_id)
        .order_by(desc(Intervention.created_at))
    ).scalars().all()


def get_patient_ref_by_code(db: Session, patient_code: str) -> Optional[PatientRef]:
    """Worker lookup: reads only the columns granted to saas_worker."""
    row = db.execute(
        select(Patient.id, Patient.patient_code).where(Patient.patient_code == patient_code)
    ).first()
    return PatientRef(id=row.id, patient_code=row.patient_code) if row else None


def patient_consent_active(db: Session, patient_id: int) -> bool:
    """Worker: the sample is stored only if consent is recorded and not withdrawn."""
    row = db.execute(
        select(Patient.consent_given_at, Patient.consent_withdrawn_at).where(Patient.id == patient_id)
    ).first()
    return row is not None and row.consent_given_at is not None and row.consent_withdrawn_at is None


def get_patient_ref_by_id(db: Session, patient_id: int) -> Optional[PatientRef]:
    """Identifiers of a patient only (IAM and worker roles)."""
    row = db.execute(
        select(Patient.id, Patient.patient_code).where(Patient.id == patient_id)
    ).first()
    return PatientRef(id=row.id, patient_code=row.patient_code) if row else None


def get_patient_ref_by_user_id(db: Session, user_id: int) -> Optional[PatientRef]:
    """Patient of an account (IAM): identifiers only."""
    row = db.execute(
        select(Patient.id, Patient.patient_code).where(Patient.user_id == user_id)
    ).first()
    return PatientRef(id=row.id, patient_code=row.patient_code) if row else None


def device_associated(db: Session, device_id: int, patient_id: int) -> bool:
    """True if the device is not revoked and belongs to the patient (worker and IAM renewal)."""
    row = db.execute(
        select(Device.id).where(
            Device.id == device_id,
            Device.patient_id == patient_id,
            Device.revoked_at.is_(None),
        )
    ).first()
    return row is not None


def get_active_device_id(db: Session, patient_id: int) -> Optional[int]:
    """Device currently associated with the patient, if any."""
    return db.execute(
        select(Device.id)
        .where(Device.patient_id == patient_id, Device.revoked_at.is_(None))
        .order_by(desc(Device.id))
    ).scalars().first()


def revoke_active_devices(db: Session, patient_id: int, when: datetime) -> int:
    """Remove the association of every active device of the patient; returns how many."""
    result = db.execute(
        update(Device)
        .where(Device.patient_id == patient_id, Device.revoked_at.is_(None))
        .values(revoked_at=when)
    )
    return result.rowcount or 0


def associate_new_device(db: Session, patient_id: int, when: datetime) -> int:
    """Associate a new device with the patient, revoking the previous one; returns its id."""
    revoke_active_devices(db, patient_id, when)
    device = Device(patient_id=patient_id, created_at=when)
    db.add(device)
    db.flush()
    return device.id


def insert_cgm_reading(
    db: Session,
    patient_id: int,
    recorded_at: datetime,
    glucose_mmol: float,
    insulin_u: float,
    insulin_next_u: List[float],
    cho_rate: float,
) -> bool:
    """
    Immutable INSERT: ON CONFLICT DO NOTHING.
    Retransmissions stay idempotent (same key = no-op), but data
    already written cannot be overwritten.
    Returns True if inserted, False if it already exists (conflict).
    """
    dialect = db.get_bind().dialect.name
    inserter = pg_insert if dialect == "postgresql" else sqlite_insert
    conflict = (
        {"constraint": "uq_cgm_patient_time"}
        if dialect == "postgresql"
        else {"index_elements": ["patient_id", "recorded_at"]}
    )
    values = {
        "patient_id": patient_id,
        "recorded_at": recorded_at,
        "glucose_mmol": glucose_mmol,
        "insulin_u": insulin_u,
        "insulin_next_u": list(insulin_next_u),
        "cho_rate": cho_rate,
    }
    stmt = inserter(CgmReading).values(**values).on_conflict_do_nothing(**conflict)
    result = db.execute(stmt)
    return result.rowcount > 0


def backfill_meal_ground_truth(
    db: Session,
    patient_id: int,
    reading_time: datetime,
    glucose_mmol: float,
) -> int:
    """
    Ground truth (P9): after a CGM reading is stored, assign the measured glucose
    to the declared meals whose target instant (declared_at + 30 min) matches
    the reading within half a CGM step (5-min grid => maximum gap 2.5 min,
    within the required +-5 min anyway) and that have no actual_glucose_30m_mmol yet.

    Meals without sensor data (NO_RECENT_DATA) have no real forecast and
    stay excluded. Returns the number of updated meals.
    """
    if reading_time.tzinfo is None:
        reading_time = reading_time.replace(tzinfo=timezone.utc)
    tolerance = timedelta(minutes=saas_settings.CGM_STEP_MINUTES / 2.0)
    window_lo = reading_time - timedelta(minutes=30) - tolerance
    window_hi = reading_time - timedelta(minutes=30) + tolerance
    # Only the columns granted to saas_worker on meals_predictions: no carbohydrates,
    # forecasts or clinical messages, which the worker does not need.
    candidates = db.execute(
        select(MealPrediction.id, MealPrediction.declared_at).where(
            MealPrediction.patient_id == patient_id,
            MealPrediction.actual_glucose_30m_mmol.is_(None),
            MealPrediction.outcome_code != "NO_RECENT_DATA",
            MealPrediction.declared_at >= window_lo,
            MealPrediction.declared_at <= window_hi,
        )
    ).all()

    ids = [
        row.id for row in candidates
        if abs(reading_time - (ensure_utc(row.declared_at) + timedelta(minutes=30))) <= tolerance
    ]
    if ids:
        db.execute(
            update(MealPrediction)
            .where(MealPrediction.id.in_(ids))
            .values(actual_glucose_30m_mmol=glucose_mmol)
            .execution_options(synchronize_session=False)
        )
    return len(ids)


MANAGER_VIEWS = ("v_manager_overview", "v_manager_risk_distribution", "v_manager_weekly_interventions")


def refresh_manager_views(db: Session) -> None:
    """
    Refresh the manager's aggregate views. On PostgreSQL they are refreshed by the owner (seed)
    or by the aggregation job, which has only the MAINTAIN privilege; CONCURRENTLY does not block
    the manager's reads. On SQLite (tests) the views are plain and always up to date.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    for view in MANAGER_VIEWS:
        db.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}"))


def revoke_jti(db: Session, jti: str, expires_at: datetime) -> None:
    if db.execute(select(RevokedToken.id).where(RevokedToken.jti == jti)).first() is None:
        db.add(RevokedToken(jti=jti, expires_at=expires_at))
