"""
FILE: saas_app/ml_client.py
PURPOSE: Synchronous HTTP client with connection pooling and retries towards the Prediction Service.

Used only by the `def` endpoints, which FastAPI runs in the thread pool: no
blocking call ends up in the event loop.
"""

import logging
import socket
import ssl
import time
from typing import Any, Dict, List, Optional

import httpx

from saas_app.clinical import MlPredictResponse
from saas_app.config import saas_settings

logger = logging.getLogger("saas-api.ml_client")

_shared_client: Optional[httpx.Client] = None
_metrics_client: Optional[httpx.Client] = None


def get_http_client() -> httpx.Client:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        verify_opt: bool | str = saas_settings.ML_CA_CERT_PATH or True
        _shared_client = httpx.Client(
            verify=verify_opt,
            timeout=httpx.Timeout(connect=1.5, read=3.0, write=1.5, pool=2.0),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
    return _shared_client


def _get_metrics_client() -> httpx.Client:
    """TLS client for scraping /metrics by pod IP: verifies the internal CA without a hostname constraint on dynamic IPs."""
    global _metrics_client
    if _metrics_client is None or _metrics_client.is_closed:
        verify_opt: bool | ssl.SSLContext = True
        if saas_settings.ML_CA_CERT_PATH:
            ctx = ssl.create_default_context(cafile=saas_settings.ML_CA_CERT_PATH)
            ctx.check_hostname = False
            verify_opt = ctx
        _metrics_client = httpx.Client(
            verify=verify_opt,
            timeout=httpx.Timeout(connect=1.5, read=3.0, write=1.5, pool=2.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _metrics_client


def close_http_client() -> None:
    global _shared_client, _metrics_client
    if _shared_client is not None and not _shared_client.is_closed:
        _shared_client.close()
    _shared_client = None
    if _metrics_client is not None and not _metrics_client.is_closed:
        _metrics_client.close()
    _metrics_client = None


class MlServiceUnavailableError(Exception):
    """Safe internal error: exposes no URL or infrastructure details to the clients."""


def call_ml_predict(
    patient_code: str,
    glucose_history: List[float],
    exogenous_inputs: List[float],
) -> MlPredictResponse:
    """Call the Prediction Service with retries on transient errors and validate the JSON contract."""
    url = saas_settings.ML_SERVICE_URL.rstrip("/") + "/predict"
    payload = {
        "patient_id": f"patient_{patient_code}",
        "glucose_history": glucose_history,
        "exogenous_inputs": exogenous_inputs,
    }
    client = get_http_client()

    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            return MlPredictResponse.model_validate(resp.json())
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.05)
        except Exception as exc:
            logger.error("Invalid ML response or HTTP error: %s", exc)
            raise MlServiceUnavailableError("ML prediction service unavailable.") from exc

    logger.error("ML service unreachable after retries: %s", last_exc)
    raise MlServiceUnavailableError("ML prediction service temporarily unreachable.")


def _resolve_ml_metric_urls() -> List[str]:
    scheme = "https" if saas_settings.ML_CA_CERT_PATH or saas_settings.ML_SERVICE_URL.startswith("https://") else "http"
    targets: List[str] = []
    try:
        infos = socket.getaddrinfo(
            saas_settings.ML_HEADLESS_HOST,
            saas_settings.ML_METRICS_PORT,
            proto=socket.IPPROTO_TCP,
        )
        seen_ips = set()
        for info in infos:
            ip = info[4][0]
            if ip not in seen_ips:
                seen_ips.add(ip)
                targets.append(f"{scheme}://{ip}:{saas_settings.ML_METRICS_PORT}/metrics")
    except socket.gaierror:
        targets.append(saas_settings.ML_SERVICE_URL.rstrip("/") + "/metrics")
    return targets


def collect_ml_pod_metrics() -> List[Dict[str, Any]]:
    """Collect /metrics from the ML pods. Called from a `def` endpoint, hence in the thread pool."""
    targets = _resolve_ml_metric_urls()
    client = _get_metrics_client()
    results: List[Dict[str, Any]] = []
    for url in targets:
        try:
            resp = client.get(url, timeout=1.5)
            if resp.status_code == 200:
                results.append(resp.json())
        except Exception as exc:
            logger.debug("ML metrics unreachable on %s: %s", url, exc)
    return results
