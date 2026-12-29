"""
FILE: saas_app/device_cli.py
PURPOSE: Command-line management of the CGM device tokens, run inside an IAM pod.

Usage:
    python -m saas_app.device_cli token --patient 591 [--patient 559 ...]
    python -m saas_app.device_cli token --all
    python -m saas_app.device_cli token --test-prefix STRESS-
    python -m saas_app.device_cli revoke --patient 591

`token` prints one line `DEVICE_TOKEN <patient_code> <token>` per patient: a token for the device
already associated with the patient, or for a new device if none is associated. The simulator and
the SLA monitor use these tokens and renew them before the expiry. `revoke` removes the
association: the samples of that device are discarded from then on.

It needs the IAM private key and the IAM database role, so it runs only in the IAM pods:
    kubectl exec -n identity deploy/diabetes-iam-api -- python -m saas_app.device_cli token --patient 591
"""

import argparse
import logging
import sys
from typing import List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from saas_app.auth import issue_for_active_device, revoke_devices
from saas_app.db import SessionLocal
from saas_app.models import Patient
from saas_app.repositories import PatientRef

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("saas-device-cli")


def _patient_refs(db: Session, codes: Sequence[str], all_patients: bool,
                  test_prefix: str = "") -> List[PatientRef]:
    query = select(Patient.id, Patient.patient_code).order_by(Patient.id)
    if test_prefix:
        query = query.where(Patient.patient_code.startswith(test_prefix, autoescape=True))
    elif not all_patients:
        query = query.where(Patient.patient_code.in_(list(codes)))
    return [PatientRef(id=row.id, patient_code=row.patient_code) for row in db.execute(query)]


def issue_tokens(codes: Sequence[str], all_patients: bool = False, test_prefix: str = "") -> int:
    """Print a token for the device of each requested patient."""
    with SessionLocal() as db:
        patients = _patient_refs(db, codes, all_patients, test_prefix)
        if test_prefix and not patients:
            print(f"No patient with a code starting with '{test_prefix}'.", file=sys.stderr)
            return 1
        missing = sorted(set(codes) - {p.patient_code for p in patients})
        if missing:
            print(f"Patients not found: {', '.join(missing)}", file=sys.stderr)
            return 1
        lines = []
        for patient in patients:
            _, token, _ = issue_for_active_device(db, patient)
            lines.append(f"DEVICE_TOKEN {patient.patient_code} {token}")
        db.commit()
    print("\n".join(lines), flush=True)
    return 0


def revoke(patient_code: str) -> int:
    """Remove the association of the patient's device."""
    with SessionLocal() as db:
        patients = _patient_refs(db, [patient_code], all_patients=False)
        if not patients:
            print(f"Patient '{patient_code}' not found.", file=sys.stderr)
            return 1
        revoked = revoke_devices(db, patients[0].id)
        db.commit()
    print(f"Devices of patient '{patient_code}' revoked: {revoked}.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m saas_app.device_cli",
        description="Management of the CGM device tokens (run inside an IAM pod).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    token_parser = subparsers.add_parser("token", help="Issue a token for the device of each patient.")
    token_group = token_parser.add_mutually_exclusive_group(required=True)
    token_group.add_argument("--patient", action="append", help="Patient code (repeatable).")
    token_group.add_argument("--all", action="store_true", help="Every patient.")
    token_group.add_argument("--test-prefix", default="",
                             help="Every patient whose code starts with this prefix (stress test patients).")
    revoke_parser = subparsers.add_parser("revoke", help="Remove the association of the patient's device.")
    revoke_parser.add_argument("--patient", required=True, help="Patient code.")
    args = parser.parse_args(argv)

    if args.command == "token":
        return issue_tokens(args.patient or [], all_patients=args.all, test_prefix=args.test_prefix)
    return revoke(args.patient)


if __name__ == "__main__":
    sys.exit(main())
