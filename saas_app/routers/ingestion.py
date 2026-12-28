"""
FILE: saas_app/routers/ingestion.py
PURPOSE: HTTP router for CGM ingestion, authenticated by the device token signed by the IAM.

The endpoint checks the signature and the expiry of the token with the public key of the IAM and
reaches neither the identity store nor the database: the association between device and patient
is checked by the ingestion worker before the samples are stored.
"""

import time
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Response, status

from saas_app.auth import bearer_token, read_device_token
from saas_app.config import saas_settings
from saas_app.db import SessionLocal
from saas_app.schemas import CgmIngestRequest, CgmIngestResponse
from saas_app.services import ingestion_service

router = APIRouter(prefix="/api/cgm", tags=["CGM Ingestion"])

_DEVICE_RATE_LIMIT = 60  # max 60 transmissions/minute per device
_DEVICE_RATE_WINDOW = 60
_device_hits: dict[int, list[float]] = {}


def _prune_device_hits(now: float) -> None:
    """Remove expired entries: without cleanup the in-memory dictionary grows without bound (N1)."""
    for key in list(_device_hits.keys()):
        recent = [t for t in _device_hits[key] if now - t < _DEVICE_RATE_WINDOW]
        if recent:
            _device_hits[key] = recent
        else:
            del _device_hits[key]


def _check_device_rate_limit(device_id: int) -> None:
    now = time.monotonic()
    _prune_device_hits(now)
    hits = _device_hits.get(device_id, [])
    if len(hits) >= _DEVICE_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Per-device rate limit exceeded.",
        )
    hits.append(now)
    _device_hits[device_id] = hits


def _device_claims(authorization: Optional[str]) -> dict:
    raw = bearer_token(authorization)
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device token missing.")
    claims = read_device_token(raw)
    if claims is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device token invalid or expired.")
    return claims


@router.post("/ingest", response_model=CgmIngestResponse)
def ingest_cgm_samples(
    payload: CgmIngestRequest,
    response: Response,
    authorization: Optional[str] = Header(default=None),
) -> CgmIngestResponse:
    # Devices come through the gateway (TLS, per-address limit); here the device token
    # and the per-device limit are checked. Device and patient come from the token.
    claims = _device_claims(authorization)
    _check_device_rate_limit(int(claims["sub"]))
    event = ingestion_service.build_transmission_event(claims, payload)

    if saas_settings.REDIS_URL:
        response.status_code = status.HTTP_202_ACCEPTED
        return ingestion_service.enqueue_transmission(event)

    # Without a queue (local single-process mode and tests) the transmission is stored at once.
    with SessionLocal() as db:
        result = ingestion_service.store_transmission(db, event)
    response.status_code = status.HTTP_201_CREATED
    return result
