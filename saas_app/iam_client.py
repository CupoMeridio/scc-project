"""
FILE: saas_app/iam_client.py
PURPOSE: In-memory model of the identity verified from the EdDSA JWT, and two-step patient
       provisioning client (ONLY doctor service -> iam with the dedicated IAM_PROVISION_TOKEN),
       which also associates, replaces and revokes the patients' CGM devices.

No service verifies tokens by calling the IAM over HTTP at each request, and `manager`
holds no credential nor network path towards the Identity Zone (V1).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

import httpx
from fastapi import HTTPException, status

from saas_app.config import saas_settings

logger = logging.getLogger("saas-api.iam_client")

_iam_http_client: Optional[httpx.Client] = None


@dataclass
class AuthenticatedUser:
    """Identity extracted from the EdDSA JWT verified locally (no IAM call)."""

    id: int
    username: str
    role: str
    is_active: bool = True
    must_change_password: bool = False


def get_iam_client() -> httpx.Client:
    global _iam_http_client
    if _iam_http_client is None or _iam_http_client.is_closed:
        verify_opt: bool | str = saas_settings.IAM_CA_CERT_PATH or True
        _iam_http_client = httpx.Client(
            verify=verify_opt,
            timeout=httpx.Timeout(connect=1.5, read=3.0, write=1.5, pool=2.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _iam_http_client


def close_iam_client() -> None:
    global _iam_http_client
    if _iam_http_client is not None and not _iam_http_client.is_closed:
        _iam_http_client.close()
    _iam_http_client = None


def _provision_headers() -> dict[str, str]:
    if not saas_settings.IAM_PROVISION_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="IAM provisioning credential not configured for this zone.",
        )
    return {"X-Provision-Token": saas_settings.IAM_PROVISION_TOKEN}


def _raise_for_iam_error(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    try:
        detail = resp.json().get("detail", "IAM error.")
    except Exception:
        detail = "IAM error."
    raise HTTPException(status_code=resp.status_code, detail=detail)


def new_provision_key() -> str:
    return uuid.uuid4().hex


def provision_patient_account_via_iam(username: str, idempotency_key: str) -> Tuple[int, str]:
    """Step 1 (pending): create credentials in the `pending` state without clinical name/email."""
    url = saas_settings.IAM_INTERNAL_URL.rstrip("/") + "/api/auth/internal/patients/provision"
    try:
        resp = get_iam_client().post(
            url,
            json={"username": username, "idempotency_key": idempotency_key},
            headers=_provision_headers(),
        )
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        logger.error("IAM service unreachable during patient provisioning: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable.",
        ) from exc

    _raise_for_iam_error(resp)
    data = resp.json()
    return int(data["user_id"]), str(data["temporary_password"])


def activate_patient_account_via_iam(user_id: int, idempotency_key: str) -> Tuple[str, datetime]:
    """Step 2 (active): activate the account after the clinical profile is committed.

    The IAM also associates the patient's CGM device and returns its first token.
    """
    url = saas_settings.IAM_INTERNAL_URL.rstrip("/") + f"/api/auth/internal/patients/{user_id}/activate"
    try:
        resp = get_iam_client().post(
            url,
            json={"idempotency_key": idempotency_key},
            headers=_provision_headers(),
        )
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        logger.error("IAM service unreachable while activating patient %s: %s", user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account created in pending state: IAM activation temporarily unavailable.",
        ) from exc

    _raise_for_iam_error(resp)
    return _device_token_of(resp.json())


def _device_token_of(data: dict) -> Tuple[str, datetime]:
    return str(data["device_token"]), datetime.fromisoformat(str(data["device_token_expires_at"]))


def _post_device_operation(path: str) -> dict:
    url = saas_settings.IAM_INTERNAL_URL.rstrip("/") + path
    try:
        resp = get_iam_client().post(url, headers=_provision_headers())
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        logger.error("IAM service unreachable during a device operation: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable.",
        ) from exc
    _raise_for_iam_error(resp)
    return resp.json()


def replace_device_via_iam(patient_id: int) -> Tuple[str, datetime]:
    """New CGM device for the patient (the previous one is revoked): its first token."""
    return _device_token_of(_post_device_operation(f"/api/auth/internal/patients/{patient_id}/device"))


def revoke_device_via_iam(patient_id: int) -> int:
    """Remove the association of the patient's CGM device; returns how many devices were revoked."""
    return int(_post_device_operation(f"/api/auth/internal/patients/{patient_id}/device/revoke")["revoked"])
