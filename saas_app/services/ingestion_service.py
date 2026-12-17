"""
FILE: saas_app/services/ingestion_service.py
PURPOSE: Asynchronous ingestion through the Redis queue + immutable persistence on PostgreSQL.
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.config import saas_settings
from saas_app.queue_client import enqueue_cgm_sample
from saas_app.repositories import PatientRef
from saas_app.schemas import CgmIngestRequest, CgmIngestResponse


def _validate_timestamp(ts: datetime) -> datetime:
    """Check that the timestamp is within the allowed window."""
    now = datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    future_limit = now + timedelta(minutes=saas_settings.CGM_TIMESTAMP_FUTURE_TOLERANCE_MINUTES)
    past_limit = now - timedelta(hours=saas_settings.CGM_TIMESTAMP_MAX_AGE_HOURS)
    if ts > future_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Timestamp in the future not allowed.",
        )
    if ts < past_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Timestamp too old.",
        )
    return ts


def enqueue_or_ingest_sample(
    db: Session, payload: CgmIngestRequest, patient: PatientRef
) -> CgmIngestResponse:
    ts = payload.recorded_at or datetime.now(timezone.utc)
    ts = _validate_timestamp(ts)

    if saas_settings.REDIS_URL:
        try:
            enqueue_cgm_sample(
                {
                    "patient_code": patient.patient_code,
                    "recorded_at": ts.isoformat(),
                    "glucose_mmol": payload.glucose_mmol,
                    "insulin_u": payload.insulin_u,
                    "insulin_next_u": payload.insulin_next_u,
                    "cho_rate": payload.cho_rate,
                }
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="CGM ingestion queue temporarily unavailable.",
            ) from exc
        return CgmIngestResponse(status="queued", patient_code=patient.patient_code, recorded_at=ts)

    return persist_sample(db, payload, patient, ts)


def persist_sample(
    db: Session, payload: CgmIngestRequest, patient: PatientRef, ts: datetime | None = None
) -> CgmIngestResponse:
    effective_ts = ts or payload.recorded_at or datetime.now(timezone.utc)
    effective_ts = _validate_timestamp(effective_ts)
    inserted = repo.insert_cgm_reading(
        db=db,
        patient_id=patient.id,
        recorded_at=effective_ts,
        glucose_mmol=payload.glucose_mmol,
        insulin_u=payload.insulin_u,
        insulin_next_u=payload.insulin_next_u,
        cho_rate=payload.cho_rate,
    )
    if inserted:
        # Ground truth (P9): the reading just stored closes the meals whose +30 min
        # has now been reached, so that forecast and measurement can be compared.
        repo.backfill_meal_ground_truth(db, patient.id, effective_ts, payload.glucose_mmol)
    db.commit()
    status_str = "ingested" if inserted else "duplicate"
    return CgmIngestResponse(status=status_str, patient_code=patient.patient_code, recorded_at=effective_ts)
