"""
===============================================================================
FILE: app/main.py
PURPOSE: ASGI web server (FastAPI) serving the ML model efficiently.
CLINICAL DATASET: OhioT1DM Type-1 Diabetes (Glucose Forecasting & Risk Classification)
GOAL:
    Expose fast, resilient REST APIs, protected by NGINX rate limiting,
    that forecast the future glucose G(t+6) and the risk class (1..7).
    
    PRODUCTION-GRADE FAIL-CLOSED ARCHITECTURE & SUPPLY CHAIN SECURITY:
    The service runs only the compiled inference through ONNX Runtime.
    At startup it verifies the SHA-256 cryptographic integrity of the artifacts
    (both model.onnx and model.onnx.data) and validates the scaler parameters.
    If a file is missing, corrupted or does not match its hash, the service refuses
    to start (fail-closed) and the probes report HTTP 503 Service Unavailable,
    so Kubernetes never routes traffic to the pod.
===============================================================================
"""

import json  # Reads the model metadata file
import logging  # Standard module for structured logs with timestamp and severity
import math  # Math functions for the anti-NaN and anti-Inf checks
import os  # File system access (checks that model.onnx exists)
import re  # Regular expressions for HTTP header sanitisation and log injection prevention
import shutil  # Safe copy/cleanup of the model cache
import ssl  # Verified TLS context towards the internal Model Repository
import threading  # Thread-safe concurrency for Service Monitoring and telemetry
import time  # Measures request processing time to compute latency
import urllib.request  # Internal download from the Model Repository without extra dependencies
from contextlib import (
    asynccontextmanager,  # Decorator defining the asynchronous lifespan handler
)
from typing import Any, Dict, Optional, Tuple

import numpy as np  # Efficient handling of numeric tensors
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import (
    JSONResponse,  # HTTP response specialised for custom JSON payloads
)

# Configuration and validated schemas
from app.config import settings
from app.schemas import (
    RISK_METADATA,
    HealthResponse,
    MetricsResponse,
    PredictionRequest,
    PredictionResponse,
)
from common import classify_glucose, mmol_to_mgdl
from common.http_security import apply_security_headers, request_id_from_header
from common.model_integrity import ModelIntegrityError, verify_model_artifacts
from common.normalization import normalize_zscore

# -----------------------------------------------------------------------------
# STRUCTURED LOG CONFIGURATION
# -----------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL, logging.INFO),
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger("diabetes-api")

# Global variables held in the Python process memory.
onnx_session = None       # ONNX Runtime InferenceSession object
model_metadata: Dict[str, Any] = {} # Version metadata and audit parameters
scaler_params: Dict[str, Any] = {}  # Means and standard deviations used to standardise the features
_init_lock = threading.Lock()
_last_repo_attempt = 0.0
_REPO_ALLOWED_FILES = frozenset({"model.onnx", "model.onnx.data", "model_metadata.json"})


def signature_required() -> bool:
    """
    Ed25519 manifest signature: always verified when the public key is configured, and
    mandatory (so without a key the model is refused) outside test and development.
    """
    return bool(settings.MODEL_SIGNING_PUBLIC_KEY_PEM) or settings.ML_ENV not in ("test", "dev")


def verify_artifacts_integrity(metadata: Dict[str, Any]) -> bool:
    """
    Verify SHA-256 of model.onnx / model.onnx.data and the Ed25519 manifest signature
    (Supply Chain Security, common/model_integrity.py). Fail-closed: False on any anomaly,
    including a public key not configured outside tests.
    """
    try:
        verify_model_artifacts(
            settings.MODEL_PATH,
            metadata,
            settings.MODEL_SIGNING_PUBLIC_KEY_PEM,
            require_signature=signature_required(),
        )
    except (ModelIntegrityError, OSError) as exc:
        logger.critical("[FAIL-CLOSED] Model artifacts not verified: %s", exc)
        return False
    logger.info(
        "[✓] SHA-256 integrity verified%s.",
        " and Ed25519 manifest signature valid" if signature_required() else " (signature not required in the test environment)",
    )
    return True


def load_model_metadata() -> bool:
    """
    Read, deserialise and strictly validate the JSON file with the metadata and the scaler.
    
    FAIL-CLOSED BEHAVIOUR:
    If the file is missing, corrupted, lacks the scaler parameters or its cryptographic
    fingerprint does not match, the function returns False and the pod never
    declares itself ready.
    """
    global model_metadata, scaler_params
    if not os.path.exists(settings.METADATA_PATH):
        logger.error(f"[FAIL-CLOSED] Metadata file not found at: {settings.METADATA_PATH}")
        model_metadata = {}
        scaler_params = {}
        return False

    try:
        with open(settings.METADATA_PATH, "r", encoding="utf-8") as f:
            metadata = json.load(f)
    except Exception as e:
        logger.error(f"[FAIL-CLOSED] Error reading the JSON in {settings.METADATA_PATH}: {e}")
        model_metadata = {}
        scaler_params = {}
        return False

    # 1. Check that the scaler normalisation statistics are present and valid
    scaler = metadata.get("scaler", {})
    required_keys = ["seq_mean", "seq_std", "exog_mean", "exog_std"]
    for key in required_keys:
        if key not in scaler or not scaler[key]:
            logger.error(f"[FAIL-CLOSED] Mandatory scaler parameter '{key}' missing or invalid in the metadata.")
            model_metadata = {}
            scaler_params = {}
            return False

    # 2. Integrity check of the model artifacts
    if not verify_artifacts_integrity(metadata):
        model_metadata = {}
        scaler_params = {}
        return False

    model_metadata = metadata
    scaler_params = scaler
    logger.info(
        f"[✓] Metadata and scaler parameters loaded: version {model_metadata.get('model_version')} "
        f"| algorithm: {model_metadata.get('model_name', 'N/A')}"
    )
    return True


def _sync_model_from_repository() -> bool:
    """
    Download the active Champion version from the internal Model Repository (`MODEL_REPO_URL`).
    Strictly fail-closed: if the repository is unreachable or the manifest is invalid,
    it never falls back to unverified copies.
    """
    repo_url = settings.MODEL_REPO_URL.strip().rstrip("/")
    if not repo_url:
        return True
    if not repo_url.startswith(("http://", "https://")):
        logger.error("[FAIL-CLOSED] Invalid MODEL_REPO_URL: %s", repo_url)
        return False

    cache_dir = settings.MODEL_CACHE_DIR
    staging_dir = cache_dir + ".staging"
    ssl_ctx = ssl.create_default_context(cafile=settings.MODEL_CA_CERT_PATH) if settings.MODEL_CA_CERT_PATH else None
    try:
        manifest_url = f"{repo_url}/models/current/manifest"
        req = urllib.request.Request(manifest_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=5.0) as resp:  # nosec B310 - validated internal http(s) URL
            manifest = json.loads(resp.read().decode("utf-8"))

        files = [f for f in manifest.get("files", []) if f in _REPO_ALLOWED_FILES]
        if "model.onnx" not in files or "model_metadata.json" not in files:
            logger.error("[FAIL-CLOSED] Incomplete repository manifest: %s", files)
            return False

        # Download by explicit version: if the repository changes its active version meanwhile
        # (publication or rollback), all the files still belong to the same version.
        version = str(manifest.get("model_version", ""))
        if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$", version):
            logger.error("[FAIL-CLOSED] Invalid version in the manifest: %r", version)
            return False

        shutil.rmtree(staging_dir, ignore_errors=True)
        os.makedirs(staging_dir, exist_ok=True)
        for fname in files:
            art_url = f"{repo_url}/models/versions/{version}/{fname}"
            art_req = urllib.request.Request(art_url)
            with urllib.request.urlopen(art_req, context=ssl_ctx, timeout=10.0) as art_resp:  # nosec B310
                data = art_resp.read()
            with open(os.path.join(staging_dir, fname), "wb") as handle:
                handle.write(data)

        shutil.rmtree(cache_dir, ignore_errors=True)
        os.replace(staging_dir, cache_dir)
        settings.MODEL_PATH = os.path.join(cache_dir, "model.onnx")
        settings.METADATA_PATH = os.path.join(cache_dir, "model_metadata.json")
        logger.info(
            "[✓] Model artifacts synchronised from the Model Repository (version %s).",
            manifest.get("model_version", "unknown"),
        )
        return True
    except Exception as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        logger.error("[FAIL-CLOSED] Sync from the Model Repository failed (%s): %s", repo_url, exc)
        return False


def initialize_model_state() -> bool:
    """Initialise metadata, SHA-256 integrity and the ONNX Runtime session thread-safely."""
    global onnx_session, _last_repo_attempt
    with _init_lock:
        _last_repo_attempt = time.monotonic()
        if settings.MODEL_REPO_URL and not _sync_model_from_repository():
            onnx_session = None
            return False

        metadata_ok = load_model_metadata()
        if not metadata_ok:
            logger.error("[FAIL-CLOSED] Startup stopped: invalid metadata or model integrity. Service NOT ready.")
            onnx_session = None
            return False

        logger.info(f"Looking for the compiled ONNX model at: {settings.MODEL_PATH}")
        try:
            import onnxruntime as ort  # High-performance C++ inference engine

            so = ort.SessionOptions()
            so.intra_op_num_threads = 1
            so.inter_op_num_threads = 1
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

            onnx_session = ort.InferenceSession(
                settings.MODEL_PATH,
                sess_options=so,
                providers=["CPUExecutionProvider"],
            )
            input_names = [inp.name for inp in onnx_session.get_inputs()]
            output_names = [out.name for out in onnx_session.get_outputs()]
            logger.info(f"[✓] Real ONNX model loaded. Inputs={input_names}, Outputs={output_names}")
            return True
        except Exception as e:
            logger.error(f"[X] Critical error loading ONNX Runtime: {e}")
            onnx_session = None
            return False


# -----------------------------------------------------------------------------
# APPLICATION LIFESPAN HANDLER (Lifespan Event)
# -----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Asynchronous lifespan handler of the web application (Lifespan Context Manager).
    Initialises ONNX Runtime only if the metadata and the integrity have been fully validated.
    """
    global onnx_session
    initialize_model_state()

    yield

    onnx_session = None
    logger.info("Service shutdown complete: ONNX sessions released.")


# -----------------------------------------------------------------------------
# TELEMETRY COLLECTION AND SERVICE MONITORING (RF18, RNF01, RNF05, RNF06)
# -----------------------------------------------------------------------------
class MetricsTracker:
    """
    Thread-safe in-memory collector of the service metrics.
    Records end-to-end HTTP processing times, SLA compliance (<= 1.0 s)
    and the aggregated distribution of clinical risk profiles for the Center Manager.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self.start_time = time.time()
        self.total_predictions = 0
        self.successful_predictions = 0
        self.failed_predictions = 0
        self.total_latency_ms = 0.0
        self.max_latency_ms = 0.0
        self.sla_compliant_count = 0
        self.risk_distribution = {i: 0 for i in range(1, 8)}

    def record_prediction(self, latency_ms: float, risk_class: Optional[int] = None, success: bool = True):
        with self._lock:
            self.total_predictions += 1
            if success:
                self.successful_predictions += 1
                self.total_latency_ms += latency_ms
                if latency_ms > self.max_latency_ms:
                    self.max_latency_ms = latency_ms
                if latency_ms <= 1000.0:
                    self.sla_compliant_count += 1
                if risk_class is not None and 1 <= risk_class <= 7:
                    self.risk_distribution[risk_class] += 1
            else:
                self.failed_predictions += 1

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            uptime = time.time() - self.start_time
            avg_lat = (self.total_latency_ms / self.successful_predictions) if self.successful_predictions > 0 else 0.0
            sla_rate = (self.sla_compliant_count / self.successful_predictions * 100.0) if self.successful_predictions > 0 else 100.0
            error_rate = (self.failed_predictions / self.total_predictions * 100.0) if self.total_predictions > 0 else 0.0
            instance_id = os.environ.get("HOSTNAME", os.environ.get("COMPUTERNAME", "local-instance"))
            return {
                "instance_id": instance_id,
                "uptime_seconds": round(uptime, 2),
                "service_status": "healthy" if (onnx_session is not None and bool(scaler_params)) else "degraded",
                "total_predictions": self.total_predictions,
                "successful_predictions": self.successful_predictions,
                "failed_predictions": self.failed_predictions,
                "error_rate": round(error_rate, 2),
                "avg_process_latency_ms": round(avg_lat, 2),
                "max_process_latency_ms": round(self.max_latency_ms, 2),
                "sla_target_ms": 1000.0,
                "sla_compliance_rate": round(sla_rate, 2),
                "risk_class_distribution": dict(self.risk_distribution),
                "model_version": model_metadata.get("model_version", "unknown"),
                "app_version": settings.VERSION
            }


metrics_tracker = MetricsTracker()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Cloud-native SaaS for predictive monitoring and early warning in Type 1 Diabetes (OhioT1DM)",
    openapi_url=None if settings.ML_ENV == "production" else "/docs/openapi.json",
    docs_url=None if settings.ML_ENV == "production" else "/docs",
    redoc_url=None if settings.ML_ENV == "production" else "/redoc",
    lifespan=lifespan
)


# -----------------------------------------------------------------------------
# SECURITY, TRACEABILITY AND LATENCY MEASUREMENT MIDDLEWARE
# -----------------------------------------------------------------------------
@app.middleware("http")
async def security_and_tracing_middleware(request: Request, call_next) -> Response:
    """
    Asynchronous HTTP middleware for distributed tracing, latency telemetry and OWASP security.
    """
    # Sanitised Request-ID (log injection / header injection): common/http_security.py
    request_id = request_id_from_header(request.headers.get("X-Request-ID", ""))
    request.state.request_id = request_id

    start_time = time.perf_counter()
    response: Response = await call_next(request)
    process_time_ms = (time.perf_counter() - start_time) * 1000.0

    # The documentation pages (outside production only) load scripts: no restrictive CSP there.
    apply_security_headers(
        response, request_id, with_csp=request.url.path not in ("/docs", "/redoc", "/docs/openapi.json")
    )
    response.headers["X-Process-Time-Ms"] = f"{process_time_ms:.2f}"

    # Service Monitoring telemetry (RF18 / RNF01): automatic end-to-end tracking
    if request.url.path == "/predict" and request.method == "POST":
        if response.status_code == 200:
            risk_cls = getattr(request.state, "risk_class", None)
            metrics_tracker.record_prediction(process_time_ms, risk_cls, success=True)
        elif response.status_code in (500, 503):
            metrics_tracker.record_prediction(process_time_ms, None, success=False)

    return response


# -----------------------------------------------------------------------------
# KUBERNETES STATUS PROBES: LIVENESS & READINESS
# -----------------------------------------------------------------------------
@app.get("/health", response_model=HealthResponse, tags=["Monitoring"])
def health() -> HealthResponse:
    """
    Kubernetes Liveness Probe: checks that the web server process is alive and responsive.
    """
    return HealthResponse(
        status="healthy",
        model_loaded=(onnx_session is not None and bool(scaler_params)),
        model_version=model_metadata.get("model_version", "unknown"),
        app_version=settings.VERSION
    )


@app.get("/ready", tags=["Monitoring"])
def ready():
    """
    Kubernetes Readiness Probe: no traffic is routed while the ONNX model or the
    normalisation parameters (scaler) are not fully loaded.
    If MODEL_REPO_URL is configured and the pod is still waiting at boot, it retries the
    synchronisation every 3 seconds and stays strictly fail-closed (503) on error.
    """
    if (
        (onnx_session is None or not scaler_params)
        and settings.MODEL_REPO_URL
        and (time.monotonic() - _last_repo_attempt) >= 3.0
    ):
        initialize_model_state()

    if onnx_session is None or not scaler_params:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "detail": "ONNX model or scaler parameters not validated in memory. Pod not ready."
            }
        )
    return HealthResponse(
        status="ready",
        model_loaded=True,
        model_version=model_metadata.get("model_version", "unknown"),
        app_version=settings.VERSION
    )


@app.get("/metrics", response_model=MetricsResponse, tags=["Monitoring"])
def get_service_metrics() -> MetricsResponse:
    """
    Service Monitoring endpoint (RF18 / RNF01 / RNF05 / RNF06):
    returns aggregated telemetry on average latency, peak latency,
    SLA compliance percentage (<= 1.0 s) and the distribution of the risk classes.
    It exposes no sensitive data of individual patients (RNF09).
    """
    return MetricsResponse(**metrics_tracker.get_metrics())


# -----------------------------------------------------------------------------
# PRE-PROCESSING AND CLINICAL CLASSIFICATION HELPERS
# -----------------------------------------------------------------------------
def prepare_model_inputs(payload: PredictionRequest) -> Tuple[np.ndarray, np.ndarray]:
    """
    Turn the validated payload into the normalised NumPy tensors ONNX expects.
    
    STRICT FAIL-CLOSED BEHAVIOUR:
    If scaler_params is not populated it raises an HTTP 503 straight away:
    raw data is NEVER fed to the neural network without normalisation.
    """
    if not scaler_params:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service not ready: scaler normalisation parameters not available."
        )

    g_hist = payload.glucose_history

    # Discrete derivative dG computed automatically when omitted
    if payload.dg_history is not None and len(payload.dg_history) == 13:
        dg_hist = payload.dg_history
    else:
        dg_hist = [0.0] + [g_hist[i] - g_hist[i - 1] for i in range(1, 13)]

    # NumPy tensor construction
    seq_raw = np.stack([g_hist, dg_hist], axis=1).astype(np.float32) # [13, 2]
    seq_batch = np.expand_dims(seq_raw, axis=0)                     # [1, 13, 2]

    exog_raw = np.array(payload.exogenous_inputs, dtype=np.float32)
    exog_batch = np.expand_dims(exog_raw, axis=0)                   # [1, 14]

    norm_seq, norm_exog = normalize_zscore(seq_batch, exog_batch, scaler_params)

    return norm_seq, norm_exog


# -----------------------------------------------------------------------------
# MAIN INFERENCE ENDPOINT: POST /predict
# -----------------------------------------------------------------------------
@app.post("/predict", response_model=PredictionResponse, tags=["Inference"])
def predict(payload: PredictionRequest, request: Request) -> PredictionResponse:
    """
    Forecast the future glucose (30-minute horizon) and determine the patient's
    clinical risk class with ONNX Runtime.
    """
    request_id = getattr(request.state, "request_id", "UNKNOWN_REQ")
    current_glucose_mmol = payload.glucose_history[-1]

    # Fail-closed check that the ONNX engine and the scaler are available
    if onnx_session is None or not scaler_params:
        logger.error(f"[SERVICE UNAVAILABLE] Request refused: ONNX session or scaler missing. IncidentID={request_id}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Inference service not ready: ONNX model or scaler not initialised."
        )

    try:
        norm_seq, norm_exog = prepare_model_inputs(payload)

        ort_inputs = {"seq": norm_seq, "exog": norm_exog}
        ort_outs = onnx_session.run(["delta_glucose"], ort_inputs)
        delta_val = float(ort_outs[0].squeeze())
        model_ver = model_metadata.get("model_version", f"onnx-v{settings.VERSION}")

        # 1. Guard against numeric corruption
        if math.isnan(delta_val) or math.isinf(delta_val):
            logger.error(f"[MATH ANOMALY] Inference produced NaN/Inf. IncidentID={request_id}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Inference failed: corrupted numeric output. Ref={request_id}"
            )

        # 2. Absolute glucose with a physiological guardrail
        raw_forecast_mmol = current_glucose_mmol + delta_val
        clamped_forecast_mmol = float(np.clip(raw_forecast_mmol, 1.0, 35.0))
        # Consistent arithmetic: the returned delta is the actual difference
        # between the clamped forecast and the current value
        effective_delta_mmol = clamped_forecast_mmol - current_glucose_mmol

        current_glucose_mg_dl = mmol_to_mgdl(current_glucose_mmol)
        forecast_mg_dl = mmol_to_mgdl(clamped_forecast_mmol)

        # 3. Clinical risk classification
        risk_class = classify_glucose(clamped_forecast_mmol)
        request.state.risk_class = risk_class
        class_info = RISK_METADATA.get(
            risk_class,
            {"label": "Undetermined band", "alert": "UNKNOWN"}
        )

        return PredictionResponse(
            patient_id=payload.patient_id,
            current_glucose_mmol_l=round(current_glucose_mmol, 2),
            current_glucose_mg_dl=round(current_glucose_mg_dl, 1),
            forecasted_glucose_mmol_l=round(clamped_forecast_mmol, 2),
            forecasted_glucose_mg_dl=round(forecast_mg_dl, 1),
            delta_glucose=round(effective_delta_mmol, 2),
            risk_class=risk_class,
            risk_label=class_info["label"],
            clinical_alert=class_info["alert"],
            model_version=model_ver,
            inference_engine="ONNX-Runtime-C++",
            request_id=request_id,
            status="success"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[INCIDENT {request_id}] Inference failure: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal error while processing the inference. Ref={request_id}"
        ) from e
