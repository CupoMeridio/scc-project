"""
FILE: saas_app/device_cli.py
PURPOSE: Command-line management of the CGM device keys (creation and revocation).

Usage:
    python -m saas_app.device_cli create --patient 591
    python -m saas_app.device_cli revoke --patient 591

The plaintext key is printed only once; the database keeps only the SHA-256 hash.
"""

import argparse
import logging
import sys
from datetime import datetime, timezone
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app import repositories as repo
from saas_app.auth import generate_device_key, hash_device_key
from saas_app.db import SessionLocal
from saas_app.models import Device, Patient

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("saas-device-cli")


def _get_patient(db: Session, patient_code: str) -> Optional[Patient]:
    return db.execute(
        select(Patient).where(Patient.patient_code == patient_code)
    ).scalar_one_or_none()


def create_key(patient_code: str) -> int:
    """Generate (or rotate) the patient's device key and print it only once."""
    with SessionLocal() as db:
        patient = _get_patient(db, patient_code)
        if patient is None:
            print(f"Patient '{patient_code}' not found.", file=sys.stderr)
            return 1

        key = generate_device_key()
        device = repo.get_device_by_patient_id(db, patient.id)
        if device is None:
            db.add(Device(patient_id=patient.id, key_hash=hash_device_key(key)))
        else:
            repo.set_device_key_hash(db, device, hash_device_key(key))
        db.commit()

        print(f"DEVICE_KEY patient_{patient_code} {key}")
    return 0


def revoke(patient_code: str) -> int:
    """Set revoked_at on the patient's device: the key is no longer accepted."""
    with SessionLocal() as db:
        patient = _get_patient(db, patient_code)
        if patient is None:
            print(f"Patient '{patient_code}' not found.", file=sys.stderr)
            return 1

        device = repo.get_device_by_patient_id(db, patient.id)
        if device is None:
            print(f"No device registered for patient '{patient_code}'.", file=sys.stderr)
            return 1

        repo.revoke_device(db, device, datetime.now(timezone.utc))
        db.commit()
        print(f"Device of patient '{patient_code}' revoked.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m saas_app.device_cli",
        description="Management of the CGM device keys.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Generate a device key and print it once.")
    create_parser.add_argument("--patient", required=True, help="OhioT1DM patient code (e.g. 591)")

    revoke_parser = subparsers.add_parser("revoke", help="Revoke a patient's device.")
    revoke_parser.add_argument("--patient", required=True, help="OhioT1DM patient code (e.g. 591)")

    args = parser.parse_args(argv)
    if args.command == "create":
        return create_key(args.patient)
    return revoke(args.patient)


if __name__ == "__main__":
    raise SystemExit(main())
