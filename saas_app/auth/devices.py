"""CGM devices in the IAM: association with a patient, token issue, renewal and revocation.

The IAM is the only service that writes the devices table. A device token names the device and
its patient and has a limited validity: the device renews it before the expiry by presenting the
current one, and the IAM issues the new token only while the device is still associated with the
patient. The ingestion endpoint checks only the signature and the expiry; the association is
checked again by the ingestion worker before a sample is stored.
"""

from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth.tokens import create_device_token, read_device_token
from saas_app.repositories import PatientRef


def associate_device(db: Session, patient: PatientRef) -> Tuple[int, str, datetime]:
    """New device for the patient (the previous one is revoked): its id, token and token expiry.

    The caller commits the transaction.
    """
    device_id = repo.associate_new_device(db, patient.id, datetime.now(timezone.utc))
    token, expires_at = create_device_token(device_id, patient.id, patient.patient_code)
    return device_id, token, expires_at


def issue_for_active_device(db: Session, patient: PatientRef) -> Tuple[int, str, datetime]:
    """Token for the device already associated with the patient; a device is associated if there is none."""
    device_id = repo.get_active_device_id(db, patient.id)
    if device_id is None:
        return associate_device(db, patient)
    token, expires_at = create_device_token(device_id, patient.id, patient.patient_code)
    return device_id, token, expires_at


def revoke_devices(db: Session, patient_id: int) -> int:
    """Remove the association of the patient's devices: their samples are discarded from now on."""
    return repo.revoke_active_devices(db, patient_id, datetime.now(timezone.utc))


def renew_device_token(db: Session, raw_token: Optional[str]) -> Tuple[str, datetime]:
    """New token for a device that presents a valid token and is still associated with its patient."""
    claims = read_device_token(raw_token)
    if claims is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device token missing, invalid or expired.")
    device_id, patient_id = int(claims["sub"]), int(claims["pid"])
    if not repo.device_associated(db, device_id, patient_id):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device revoked or no longer associated.")
    return create_device_token(device_id, patient_id, str(claims.get("pcd", "")))
