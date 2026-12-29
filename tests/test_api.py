"""
===============================================================================
FILE: tests/test_api.py
PURPOSE: Automated test suite (unit and integration tests) with pytest.
CLINICAL CONTEXT:
    Checks the API contract, the ONNX inference, the responses of the Kubernetes
    probes (Health and Readiness) and the rejection of anomalous data
    (numeric corruption, non-physiological values, arrays of the wrong length).
===============================================================================
"""

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from common import classify_glucose


@pytest.fixture
def client():
    """
    Test fixture creating the HTTP test client.
    The context manager 'with TestClient(app) as test_client:' explicitly runs
    the ASGI lifespan (Lifespan Context Manager):
    - initialises the metadata and the ONNX runtime before the tests;
    - hands 'test_client' to the test functions;
    - performs the graceful teardown after the tests.
    """
    with TestClient(app) as test_client:
        yield test_client


def test_health_liveness(client: TestClient):
    """
    TEST 1: Kubernetes Liveness Probe (/health).
    - The web process is alive and answers HTTP 200.
    - The payload contains the 'healthy' status and the application version.
    """
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert "app_version" in data
    assert "model_loaded" in data


def test_ready_readiness_probe(client: TestClient):
    """
    TEST 2: Readiness Probe (/ready) in steady state.
    - With the ONNX model in memory it answers 200 OK and reports model_loaded=True.
    """
    response = client.get("/ready")
    from app.main import onnx_session
    if onnx_session is not None:
        assert response.status_code == 200
        assert response.json()["status"] == "ready"
        assert response.json()["model_loaded"] is True
    else:
        assert response.status_code == 503


def test_ready_readiness_gate_missing_model(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """
    TEST 3: Readiness gate with the model file missing.
    - Simulates a configuration where the ONNX file is not available.
    - The readiness probe answers strictly HTTP 503 Service Unavailable,
      so Kubernetes routes no clinical traffic to an uninitialised pod.
    """
    missing_model_path = str(tmp_path / "non_existent_model.onnx")
    monkeypatch.setattr(settings, "MODEL_PATH", missing_model_path)
    from app import main
    monkeypatch.setattr(main, "onnx_session", None)
    
    with TestClient(app) as test_client:
        response = test_client.get("/ready")
        assert response.status_code == 503
        data = response.json()
        assert data["status"] == "not_ready"


def test_predict_without_model_returns_503(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """
    TEST 4: /predict is protected when the ONNX model is missing.
    - Called without a loaded ONNX session it returns HTTP 503 instead of a 500 crash.
    """
    missing_model_path = str(tmp_path / "non_existent_model.onnx")
    monkeypatch.setattr(settings, "MODEL_PATH", missing_model_path)
    from app import main
    monkeypatch.setattr(main, "onnx_session", None)
    
    with TestClient(app) as test_client:
        payload = {
            "patient_id": "TEST_PATIENT",
            "glucose_history": [5.5] * 13
        }
        response = test_client.post("/predict", json=payload)
        assert response.status_code == 503
        assert "not ready" in response.json()["detail"].lower()


def test_scaler_fail_closed_behavior(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """
    TEST 4-BIS: fail-closed behaviour when the scaler is missing or corrupted.
    - If the metadata lacks the scaler parameters, /ready and /predict return 503,
      so the model never receives raw data and never answers with wrong forecasts.
    """
    import json
    invalid_meta_path = str(tmp_path / "missing_scaler_metadata.json")
    with open(invalid_meta_path, "w") as f:
        json.dump({"model_version": "1.0.0"}, f) # No 'scaler' block
        
    monkeypatch.setattr(settings, "METADATA_PATH", invalid_meta_path)
    from app import main
    monkeypatch.setattr(main, "onnx_session", None)
    monkeypatch.setattr(main, "scaler_params", {})
    
    with TestClient(app) as test_client:
        # 1. /ready must refuse the ready state
        ready_resp = test_client.get("/ready")
        assert ready_resp.status_code == 503
        
        # 2. /predict must reject the inference (fail-closed)
        payload = {
            "patient_id": "TEST_PATIENT",
            "glucose_history": [5.5] * 13
        }
        pred_resp = test_client.post("/predict", json=payload)
        assert pred_resp.status_code == 503
        assert "not ready" in pred_resp.json()["detail"].lower()


def test_integrity_hash_mismatch_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """
    TEST 4-TER: Supply Chain Security (SHA-256 mismatch).
    - If the model weights are tampered with or the hash in the metadata does not match,
      loading fails at startup and the service declares itself not ready (HTTP 503).
    """
    import json

    from app import main
    
    # Metadata file with a tampered/fake hash
    tampered_meta_path = str(tmp_path / "tampered_metadata.json")
    tampered_meta = {
        "model_version": "1.0.0",
        "artifacts_integrity": {
            "model.onnx": "0000000000000000000000000000000000000000000000000000000000000000"
        },
        "scaler": {
            "seq_mean": [0.0, 0.0],
            "seq_std": [1.0, 1.0],
            "exog_mean": [0.0] * 14,
            "exog_std": [1.0] * 14
        }
    }
    with open(tampered_meta_path, "w") as f:
        json.dump(tampered_meta, f)
        
    monkeypatch.setattr(settings, "METADATA_PATH", tampered_meta_path)
    monkeypatch.setattr(main, "onnx_session", None)
    monkeypatch.setattr(main, "scaler_params", {})
    
    with TestClient(app) as test_client:
        response = test_client.get("/ready")
        assert response.status_code == 503


def test_predict_valid_clinical_payload(client: TestClient):
    """
    TEST 5: /predict with a valid, compliant payload.
    WHAT IT CHECKS:
    - HTTP 200 response with well-formed JSON.
    - Patient 'PATIENT_540' is tracked.
    - The glucose estimates in mmol/L and mg/dL are consistent and physiological.
    - The risk class is an integer between 1 and 7.
    - The response includes the X-Request-ID header and the latency measurement.
    """
    valid_payload = {
        "patient_id": "PATIENT_540",
        "glucose_history": [
            4.2, 4.0, 3.8, 3.6, 3.5, 3.7, 3.9, 4.3, 5.0, 5.5, 6.1, 6.7, 7.3
        ],
        "exogenous_inputs": [
            3.6, 0.0,
            3.8, 0.0,
            3.9, 0.0,
            4.1, 0.0,
            4.2, 0.0,
            4.3, 0.0,
            4.5, 0.0
        ]
    }
    response = client.post("/predict", json=valid_payload)
    assert response.status_code == 200
    data = response.json()
    assert data["patient_id"] == "PATIENT_540"
    assert data["current_glucose_mmol_l"] == 7.3
    assert 1.0 <= data["forecasted_glucose_mmol_l"] <= 35.0
    assert 1 <= data["risk_class"] <= 7
    assert "risk_label" in data
    assert "clinical_alert" in data
    assert data["inference_engine"] == "ONNX-Runtime-C++"
    assert "request_id" in data
    assert response.headers.get("X-Request-ID") is not None


def test_predict_invalid_history_length(client: TestClient):
    """
    TEST 6: glucose histories with the wrong number of intervals are refused.
    - A list of only 5 elements instead of 13 is caught by Pydantic,
      which returns HTTP 422 Unprocessable Entity straight away.
    """
    invalid_payload = {
        "patient_id": "PATIENT_SHORT_HISTORY",
        "glucose_history": [5.0, 5.2, 5.4, 5.6, 5.8] # Only 5 intervals
    }
    response = client.post("/predict", json=invalid_payload)
    assert response.status_code == 422


def test_predict_out_of_bounds_clinical_values(client: TestClient):
    """
    TEST 7: biomedical parameters outside the physiological scale are refused.
    - A negative or absurd glucose value (-5.0 mmol/L or 100.0 mmol/L)
      violates the biological constraints and is rejected with HTTP 422.
    """
    invalid_glucose = {
        "patient_id": "PATIENT_OUT_OF_BOUNDS",
        "glucose_history": [5.0] * 12 + [-5.0] # Negative value
    }
    response = client.post("/predict", json=invalid_glucose)
    assert response.status_code == 422


def test_predict_nan_rejection(client: TestClient):
    """
    TEST 8: protection against non-numeric values (null or corrupted strings).
    - Injected null or non-numeric values are rejected by Pydantic with HTTP 422,
      preventing corruption of the linear algebra in the ONNX runtime.
    """
    # 1. null injection (JSON standard for missing/corrupted values)
    invalid_null = {
        "patient_id": "PATIENT_NULL",
        "glucose_history": [5.0] * 12 + [None]
    }
    response = client.post("/predict", json=invalid_null)
    assert response.status_code == 422

    # 2. Non-numeric string injection
    invalid_str = {
        "patient_id": "PATIENT_STR",
        "glucose_history": [5.0] * 12 + ["corrupted_signal"]
    }
    response_str = client.post("/predict", json=invalid_str)
    assert response_str.status_code == 422


def test_predict_invalid_exogenous_length(client: TestClient):
    """
    TEST 9: exogenous vectors of the wrong size are refused.
    - The exogenous vector needs 14 values; sending 4 values returns HTTP 422.
    """
    invalid_exog = {
        "patient_id": "PATIENT_BAD_EXOG",
        "glucose_history": [5.0] * 13,
        "exogenous_inputs": [1.0, 2.0, 3.0, 4.0] # Only 4 values instead of 14
    }
    response = client.post("/predict", json=invalid_exog)
    assert response.status_code == 422


def test_predict_dg_history_validation(client: TestClient):
    """
    TEST 10: validation of the optional dg_history time series.
    - A valid array of 13 finite values is accepted (HTTP 200).
    - An array of the wrong size or with out-of-range values is refused with HTTP 422.
    """
    valid_payload = {
        "patient_id": "PATIENT_DG_VALID",
        "glucose_history": [5.0] * 13,
        "dg_history": [0.0] + [0.2] * 12
    }
    res_valid = client.post("/predict", json=valid_payload)
    assert res_valid.status_code == 200

    invalid_len = {
        "patient_id": "PATIENT_DG_INVALID_LEN",
        "glucose_history": [5.0] * 13,
        "dg_history": [0.0, 0.1, 0.2] # Only 3 values instead of 13
    }
    assert client.post("/predict", json=invalid_len).status_code == 422

    out_of_bounds = {
        "patient_id": "PATIENT_DG_OUT_OF_BOUNDS",
        "glucose_history": [5.0] * 13,
        "dg_history": [0.0] * 12 + [50.0] # Biologically impossible derivative (+50 mmol/L in 5 min)
    }
    assert client.post("/predict", json=out_of_bounds).status_code == 422


def test_predict_exogenous_upper_bounds(client: TestClient):
    """
    TEST 11: maximum physiological limits on the exogenous inputs.
    - Insulin boluses > 100 U or meals > 300 g are rejected with HTTP 422.
    """
    excessive_insulin = {
        "patient_id": "PATIENT_OVERDOSE",
        "glucose_history": [5.0] * 13,
        "exogenous_inputs": [150.0, 0.0] + [0.0] * 12 # 150 U of insulin (> 100 U)
    }
    assert client.post("/predict", json=excessive_insulin).status_code == 422

    excessive_carbs = {
        "patient_id": "PATIENT_EXCESSIVE_CARBS",
        "glucose_history": [5.0] * 13,
        "exogenous_inputs": [0.0, 25.0] + [0.0] * 12 # CHO absorption rate > 15.0
    }
    assert client.post("/predict", json=excessive_carbs).status_code == 422


def test_request_id_sanitization_defense(client: TestClient):
    """
    TEST 12: X-Request-ID sanitisation against log/header injection.
    - If the client sends a header with special characters (CRLF or script injection),
      the middleware generates a safe, compliant ID.
    """
    malicious_header = "REQ-123\r\nInjected-Header: bad\n<script>"
    response = client.get("/health", headers={"X-Request-ID": malicious_header})
    assert response.status_code == 200
    safe_id = response.headers.get("X-Request-ID")
    assert safe_id is not None
    assert "\r" not in safe_id and "\n" not in safe_id and "<" not in safe_id


def test_discrete_risk_classes_boundaries():
    """
    TEST 13: strict thresholds separating the 7 clinical risk classes.
    Bands (mmol/L): [0, 3.0) -> 1, [3.0, 3.9) -> 2, [3.9, 5.0) -> 3,
                    [5.0, 7.8) -> 4, [7.8, 10.0) -> 5, [10.0, 13.9) -> 6, >= 13.9 -> 7.
    """
    assert classify_glucose(2.5) == 1
    assert classify_glucose(3.0) == 2
    assert classify_glucose(3.89) == 2
    assert classify_glucose(3.9) == 3
    assert classify_glucose(4.99) == 3
    assert classify_glucose(5.0) == 4
    assert classify_glucose(7.79) == 4
    assert classify_glucose(7.8) == 5
    assert classify_glucose(9.99) == 5
    assert classify_glucose(10.0) == 6
    assert classify_glucose(13.89) == 6
    assert classify_glucose(13.9) == 7
    assert classify_glucose(25.0) == 7
    # Values that are not a glucose reading: they raise, they do not fall back to class 7.
    for invalid in (float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError):
            classify_glucose(invalid)


def test_metrics_monitoring_endpoint(client: TestClient):
    """
    TEST 14: Service Monitoring endpoint (/metrics).
    - Answers HTTP 200 with a complete MetricsResponse schema including instance_id.
    - Records SLA compliance (1000 ms), process latency and anonymised distributions.
    """
    res_initial = client.get("/metrics")
    assert res_initial.status_code == 200
    metrics_init = res_initial.json()
    assert "instance_id" in metrics_init
    assert len(metrics_init["instance_id"]) > 0
    assert "uptime_seconds" in metrics_init
    assert metrics_init["uptime_seconds"] >= 0.0
    assert metrics_init["service_status"] in ["healthy", "degraded"]
    assert metrics_init["sla_target_ms"] == 1000.0
    assert "risk_class_distribution" in metrics_init

    # Runs a real hypoglycemic prediction (class 1) and checks that the counters update,
    # so the value is not a hardcoded fallback
    valid_payload = {
        "patient_id": "METRICS_TEST_PATIENT",
        "glucose_history": [2.2] * 13,
        "exogenous_inputs": [0.0] * 14
    }
    res_pred = client.post("/predict", json=valid_payload)
    assert res_pred.status_code == 200
    pred_risk = res_pred.json()["risk_class"]
    assert pred_risk == 1

    res_after = client.get("/metrics")
    assert res_after.status_code == 200
    metrics_after = res_after.json()
    assert metrics_after["total_predictions"] >= 1
    assert metrics_after["successful_predictions"] >= 1
    assert "error_rate" in metrics_after
    assert metrics_after["error_rate"] >= 0.0
    assert metrics_after["avg_process_latency_ms"] > 0.0
    assert metrics_after["max_process_latency_ms"] >= metrics_after["avg_process_latency_ms"]
    assert metrics_after["sla_compliance_rate"] >= 0.0
    # JSON deserialises integer dictionary keys as strings ("1", "2", ...)
    assert "1" in metrics_after["risk_class_distribution"]
    assert metrics_after["risk_class_distribution"]["1"] >= 1


def test_metrics_no_double_counting_on_error(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """
    TEST 15: errors are counted once.
    - Simulates a failure and checks that failed_predictions and total_predictions
      both grow by exactly 1.
    """
    m_before = client.get("/metrics").json()
    total_before = m_before["total_predictions"]
    failed_before = m_before["failed_predictions"]

    from app import main
    # Simulates a NaN numeric anomaly in the output of onnx_session.run
    class FakeSession:
        def run(self, output_names, input_feed):
            import numpy as np
            return [np.array([float("nan")])]

    monkeypatch.setattr(main, "onnx_session", FakeSession())

    payload = {
        "patient_id": "NAN_TEST_PATIENT",
        "glucose_history": [5.5] * 13,
        "exogenous_inputs": [0.0] * 14
    }
    res = client.post("/predict", json=payload)
    assert res.status_code == 500

    m_after = client.get("/metrics").json()
    assert m_after["total_predictions"] == total_before + 1
    assert m_after["failed_predictions"] == failed_before + 1
