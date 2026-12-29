"""
FILE: saas_app/services/ingestion_service.py
PURPOSE: CGM transmissions: queued by the ingestion endpoint, stored by the ingestion worker.

The endpoint knows only the claims of the device token and never reaches the database: it
validates the readings and puts the transmission in the Redis queue. The worker stores it only
if the device is still associated with the patient and the patient's consent is active.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.config import saas_settings
from saas_app.queue_client import enqueue_cgm_sample
from saas_app.schemas import CgmIngestRequest, CgmIngestResponse, CgmSample

logger = logging.getLogger("saas-api.ingestion")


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


def build_transmission_event(claims: Dict[str, Any], payload: CgmIngestRequest) -> Dict[str, Any]:
    """Queue event of a transmission: device and patient from the token, validated readings."""
    for sample in payload.samples:
        _validate_timestamp(sample.recorded_at)
    return {
        "device_id": int(claims["sub"]),
        "patient_id": int(claims["pid"]),
        "patient_code": str(claims.get("pcd", "")),
        "samples": [sample.model_dump(mode="json") for sample in payload.samples],
    }


def enqueue_transmission(event: Dict[str, Any]) -> CgmIngestResponse:
    """Put the transmission in the ingestion queue (ingestion endpoint)."""
    try:
        enqueue_cgm_sample(event)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CGM ingestion queue temporarily unavailable.",
        ) from exc
    return CgmIngestResponse(status="queued", patient_code=event["patient_code"], samples=len(event["samples"]))


def persist_sample(db: Session, sample: CgmSample, patient_id: int) -> bool:
    """Insert one reading, ignoring it if already stored; True if it is new. The caller commits."""
    recorded_at = _validate_timestamp(sample.recorded_at)
    inserted = repo.insert_cgm_reading(
        db=db,
        patient_id=patient_id,
        recorded_at=recorded_at,
        glucose_mmol=sample.glucose_mmol,
        insulin_u=sample.insulin_u,
        insulin_next_u=sample.insulin_next_u,
        cho_rate=sample.cho_rate,
    )
    if inserted:
        # Ground truth (P9): the reading just stored closes the meals whose +30 min
        # has now been reached, so that forecast and measurement can be compared.
        repo.backfill_meal_ground_truth(db, patient_id, recorded_at, sample.glucose_mmol)
    return inserted


def store_transmission(db: Session, event: Dict[str, Any], commit: bool = True) -> CgmIngestResponse:
    """Store a queued transmission (ingestion worker).

    The samples are discarded when the device is revoked or no longer associated with the
    patient, and when the patient's consent is missing or withdrawn. With commit=False the caller
    commits, so that the worker stores a batch of transmissions in one transaction.
    """
    device_id, patient_id = int(event["device_id"]), int(event["patient_id"])
    patient_code = str(event.get("patient_code", ""))
    samples: List[CgmSample] = [CgmSample.model_validate(s) for s in event["samples"]]
    if not repo.device_associated(db, device_id, patient_id):
        logger.info("Transmission discarded: device %s revoked or not associated with patient id %s.",
                    device_id, patient_id)
        return CgmIngestResponse(status="discarded", patient_code=patient_code, samples=0)
    if not repo.patient_consent_active(db, patient_id):
        # Without consent (or after withdrawal) the samples are never stored.
        logger.info("Transmission discarded: consent missing or withdrawn (patient id %s).", patient_id)
        return CgmIngestResponse(status="discarded", patient_code=patient_code, samples=0)
    new_samples = 0
    for sample in samples:
        try:
            new_samples += persist_sample(db, sample, patient_id)
        except HTTPException:
            # A reading that aged out of the window while queued is skipped, not retried.
            logger.info("Reading of %s outside the accepted window: skipped.", sample.recorded_at.isoformat())
    if commit:
        db.commit()
    return CgmIngestResponse(status="stored", patient_code=patient_code, samples=new_samples)
