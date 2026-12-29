"""
===============================================================================
FILE: app/schemas.py
PURPOSE: Data validation schemas (input and output) with Pydantic v2.
CLINICAL CONTEXT:
    Validation of the glucose time series of the OhioT1DM dataset.
    Includes strict physiological checks (anti-NaN, admissible biological ranges)
    and a structured response with clinical risk bands 1 to 7.
===============================================================================
"""

import math  # Standard math module, used to detect non-numeric (NaN) or infinite (Inf) values
from typing import Dict, List, Optional  # Static type annotations

from pydantic import (  # Pydantic v2 base classes and validation decorators
    BaseModel,
    Field,
    field_validator,
)

from common import RISK_CLASSES

# -----------------------------------------------------------------------------
# CONSTANTS FOR HUMAN PHYSIOLOGICAL LIMITS (CLINICAL SAFETY RANGE)
# -----------------------------------------------------------------------------
# If a CGM (Continuous Glucose Monitor) sensor sends values outside these thresholds,
# the sensor is disconnected, damaged or faulty.
#
# Standard conversion: 1 mmol/L = 18.018 mg/dL.
GLUCOSE_MIN_MMOL = 1.0   # mmol/L (~18 mg/dL): extreme lower limit compatible with life
GLUCOSE_MAX_MMOL = 35.0  # mmol/L (~630 mg/dL): full scale of modern medical CGM sensors
CHO_RATE_MAX = 15.0      # Hovorka carbohydrate absorption rate (OhioT1DM max ~6.5)
INSULIN_MAX_U = 100.0    # Maximum insulin level / delivery per step (OhioT1DM I(t+k))

# Labels, ranges and alerts of the 7 classes: defined once in common.RISK_CLASSES.
RISK_METADATA: Dict[int, Dict[str, str]] = RISK_CLASSES


class PredictionRequest(BaseModel):
    """
    Schema of the HTTP POST request body sent to the server (/predict).
    Pydantic validates the incoming JSON before any line of application logic
    runs, stopping injection attempts and corrupted data at the source.
    """

    # patient_id: anonymised patient identifier (e.g. 'PATIENT_540')
    # - min_length=1: rejects empty strings
    # - max_length=64: prevents memory exhaustion attacks
    # - regex pattern: accepts ONLY letters, digits, underscores and hyphens, blocking special characters
    patient_id: str = Field(
        default="ANONYMOUS_PATIENT",
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-]+$",
        description="Anonymised patient or sensor ID (alphanumeric, hyphens, underscores)"
    )

    # glucose_history: 13 consecutive glucose measurements (in mmol/L)
    # Covers 60 minutes of monitoring (1 measurement every 5 minutes: from G(t-12) to G(t))
    glucose_history: List[float] = Field(
        ...,
        description="13 consecutive glucose measurements, one every 5 min (G(t-12) to G(t)), in mmol/L",
        json_schema_extra={
            "example": [
                4.2, 4.0, 3.8, 3.6, 3.5, 3.7, 3.9, 4.3, 5.0, 5.5, 6.1, 6.7, 7.3
            ]
        }
    )

    # exogenous_inputs: 14 carbohydrate and insulin features [I(t), CHO(t), I(t+1..6), CHO(t+1..6)]
    # If the patient entered no meals or boluses, the list defaults to all zeros
    exogenous_inputs: Optional[List[float]] = Field(
        default_factory=lambda: [0.0] * 14,
        description="14 values: [I(t), CHO(t)] + 6 planned [I(t+k), CHO(t+k)] pairs. Default: all zeros.",
        json_schema_extra={
            "example": [
                3.6, 0.0,
                3.8, 0.0,
                3.9, 0.0,
                4.1, 0.0,
                4.2, 0.0,
                4.3, 0.0,
                4.5, 0.0
            ]
        }
    )

    # dg_history: 13 optional glucose variation values dG(t-m).
    # If omitted or None, the API computes the discrete derivative dG = G(t) - G(t-1).
    dg_history: Optional[List[float]] = Field(
        default=None,
        description="13 optional dG derivative values. When omitted they are computed from the time series."
    )

    @field_validator("dg_history")
    @classmethod
    def validate_dg_history(cls, dg: Optional[List[float]]) -> Optional[List[float]]:
        """
        Check that the optional dG derivative series holds exactly 13 finite values
        within the physiological rate-of-change limits [-15.0, 15.0] mmol/L/5min.
        """
        if dg is None:
            return None
        if len(dg) != 13:
            raise ValueError(
                f"The dG derivative series must contain exactly 13 measurements, received {len(dg)}."
            )
        for idx, val in enumerate(dg):
            if math.isnan(val) or math.isinf(val):
                raise ValueError(f"Non-numeric value (NaN/Inf) in derivative #{idx}.")
            if not (-15.0 <= val <= 15.0):
                raise ValueError(
                    f"dG derivative at step #{idx} ({val:.2f} mmol/L/5min) outside the physiological limits [-15.0, 15.0]."
                )
        return dg

    @field_validator("glucose_history")
    @classmethod
    def validate_glucose_history(cls, history: List[float]) -> List[float]:
        """
        Check the structural integrity and physiological ranges of the glucose time series.
        An anomalous or corrupted value raises a ValueError, which FastAPI turns
        into an HTTP 422 Unprocessable Entity response.
        """
        if len(history) != 13:
            raise ValueError(
                f"The glucose history must contain exactly 13 measurements (60 minutes), received {len(history)}."
            )

        for idx, val in enumerate(history):
            if math.isnan(val) or math.isinf(val):
                raise ValueError(f"Non-numeric value (NaN/Inf) at measurement #{idx}.")
            if not (GLUCOSE_MIN_MMOL <= val <= GLUCOSE_MAX_MMOL):
                raise ValueError(
                    f"Glucose at step #{idx} ({val:.2f} mmol/L) outside the admissible physiological limits "
                    f"[{GLUCOSE_MIN_MMOL:.1f} - {GLUCOSE_MAX_MMOL:.1f} mmol/L]."
                )

        return history

    @field_validator("exogenous_inputs")
    @classmethod
    def validate_exogenous(cls, exog: Optional[List[float]]) -> List[float]:
        """
        Check that the exogenous vector holds exactly 14 valid numeric elements.
        """
        if exog is None:
            return [0.0] * 14
        if len(exog) != 14:
            raise ValueError(
                f"The exogenous input vector must contain exactly 14 values, received {len(exog)}."
            )
        for idx, val in enumerate(exog):
            if math.isnan(val) or math.isinf(val):
                raise ValueError(f"Non-numeric value (NaN/Inf) in exogenous input #{idx}.")
            if val < 0.0:
                raise ValueError(f"Negative value not allowed for exogenous input #{idx}: {val}.")
            # Clinical upper bounds: even indices = insulin I(t+k) (<=100), odd = Hovorka CHO absorption rate (<=15)
            max_limit = INSULIN_MAX_U if idx % 2 == 0 else CHO_RATE_MAX
            if val > max_limit:
                label = "Insulin" if idx % 2 == 0 else "CHO rate"
                raise ValueError(
                    f"Excessive value for {label} at step #{idx}: {val:.1f} (maximum allowed: {max_limit:.1f})."
                )
        return exog


class PredictionResponse(BaseModel):
    """
    Formal schema of the HTTP 200 response returned to the client / medical device.
    Gives the forecast both in international units (mmol/L) and in the clinical unit
    used in Italy (mg/dL), together with the risk class and the alert level.
    """
    patient_id: str = Field(..., description="Patient identifier")
    current_glucose_mmol_l: float = Field(..., description="Current glucose G(t) in mmol/L")
    current_glucose_mg_dl: float = Field(..., description="Current glucose converted to mg/dL (G * 18.018)")
    forecasted_glucose_mmol_l: float = Field(..., description="Glucose forecast at +30 minutes (G(t+6)) in mmol/L")
    forecasted_glucose_mg_dl: float = Field(..., description="Forecast at +30 minutes converted to mg/dL")
    delta_glucose: float = Field(..., description="Estimated glucose change over the next 30 minutes (mmol/L)")
    risk_class: int = Field(..., description="Clinical risk class (1: Severe Hypoglycemia ... 7: Severe Hyperglycemia)")
    risk_label: str = Field(..., description="Text description of the risk band")
    clinical_alert: str = Field(..., description="Clinical alert code: OPTIMAL, NORMAL, ELEVATED, WARNING_*, CRITICAL_*")
    model_version: str = Field(..., description="Version of the ML model loaded in memory")
    inference_engine: str = Field(default="ONNX-Runtime-C++", description="Inference execution engine")
    request_id: str = Field(..., description="Unique transaction tracking identifier (audit log)")
    status: str = "success"


class HealthResponse(BaseModel):
    """
    Schema of the response for the Kubernetes container status probes:
    - Liveness Probe (/health): checks that the web process is alive.
    - Readiness Probe (/ready): checks that the model is available to serve traffic.
    """
    status: str          # E.g. "healthy" or "ready"
    model_loaded: bool   # True when the ONNX runtime is initialised in RAM
    model_version: str  # Model version read from the metadata
    app_version: str    # FastAPI application version


class MetricsResponse(BaseModel):
    """
    Formal schema of the telemetry and Service Monitoring response (GET /metrics).
    Meets requirements RF18, RNF01, RNF05, RNF06 for the Center Manager dashboard.
    Aggregates the statistics without exposing personal data (RNF09).
    With multiple replicas (e.g. 3 Kubernetes pods) it returns the pod-local
    telemetry of the specific instance identified by instance_id.
    """
    instance_id: str = Field(..., description="Identifier of the serving pod or host (e.g. Kubernetes hostname)")
    uptime_seconds: float = Field(..., description="Seconds since the web process started")
    service_status: str = Field(..., description="Overall service status ('healthy' or 'degraded')")
    total_predictions: int = Field(..., description="Total number of predictions processed by this instance")
    successful_predictions: int = Field(..., description="Number of predictions completed successfully")
    failed_predictions: int = Field(..., description="Number of predictions failed because of internal errors or corrupted data (HTTP 500/503)")
    error_rate: float = Field(default=0.0, description="Error percentage over all requests (contractual SLA: <= 0.5%)")
    avg_process_latency_ms: float = Field(..., description="Average HTTP processing time of a request in milliseconds (Pydantic and ONNX included)")
    max_process_latency_ms: float = Field(..., description="Peak HTTP processing time in milliseconds")
    sla_target_ms: float = Field(default=1000.0, description="Maximum contractual threshold set by the SLA (1.0 s / 1000 ms)")
    sla_compliance_rate: float = Field(..., description="Percentage of predictions processed in <= 1000 ms")
    risk_class_distribution: Dict[int, int] = Field(
        ...,
        description="Aggregated, anonymised distribution of the predictions by clinical risk class (1..7)"
    )
    model_version: str = Field(..., description="Version of the ML model currently running")
    app_version: str = Field(..., description="Version of the FastAPI service")
