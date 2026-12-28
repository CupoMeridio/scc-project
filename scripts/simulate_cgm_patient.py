#!/usr/bin/env python3
# ==============================================================================
# SCRIPT: simulate_cgm_patient.py
# PURPOSE: Continuous Glucose Monitoring (CGM) sensor and patient diary simulator.
#        It streams the clinical time series of the OhioT1DM dataset
#        and queries the cloud infrastructure (Kubernetes Ingress / FastAPI),
#        sending 60-minute time windows in 5-minute steps.
# ==============================================================================

import argparse
import csv
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Conversion constants and international clinical cutoffs (OhioT1DM)
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from common import MMOL_TO_MGDL  # noqa: E402
from common.dataset_split import ohio_csv_path, replay_rows  # noqa: E402
from common.token_times import token_times  # noqa: E402
from saas_app.clinical import map_prediction_to_outcome  # noqa: E402


def map_clinical_to_patient_outcome(
    forecasted_mmol: float,
    current_cho: float,
    diet_limit: float,
) -> Tuple[str, str, bool]:
    """
    Outcome shown to the patient (RF06) with the same rule as the app (saas_app.clinical),
    with the standard 3.9-10.0 mmol/L targets.

    The only difference is the diet: the simulator does not know the grams of the meal, only the
    Hovorka absorption rate of the CSV, so the comparison with the demo threshold
    `diet_limit` (same unit) is applied here, only when the forecast glucose is regular.

    Returns: (outcome_code, outcome_message, doctor_flag)
    """
    _, code, message, flag = map_prediction_to_outcome(forecasted_mmol, carbs_g=0.0, diet_limit_g=float("inf"))
    if code == "PROCEED_REGULAR" and current_cho > diet_limit:
        return (
            "PROCEED_WITH_WARNING",
            f"Proceed with warning: glucose in target, but carbohydrate absorption ({current_cho:.2f} a.u.) "
            f"above the demo threshold ({diet_limit:.2f} a.u.).",
            False,
        )
    return code, message, flag


def load_patient_records(
    csv_path: Path,
    max_steps: int = 0
) -> List[Dict[str, Any]]:
    """
    Read the patient's CSV file and extract the CGM sensor time sequences,
    the exogenous values (insulin and meals) and the real targets annotated in the dataset.
    It uses only the replay part of the CSV (common/dataset_split.py): the held-out part
    stays out of the cluster as a benchmark.
    """
    if not csv_path.exists():
        raise FileNotFoundError(f"Patient CSV file not found: {csv_path}")

    records: List[Dict[str, Any]] = []
    with open(csv_path, mode="r", encoding="utf-8") as f:
        reader = replay_rows(list(csv.DictReader(f)))
        for idx, row in enumerate(reader):
            if max_steps > 0 and idx >= max_steps:
                break

            # The 13 historical glucose samples (from t-12 to t)
            glucose_history: List[float] = []
            for step in range(12, 0, -1):
                col_name = f"G(t-{step})"
                glucose_history.append(float(row[col_name]))
            glucose_history.append(float(row["G(t)"]))

            # The 14 exogenous inputs [I(t), CHO(t), I(t+1..6), CHO(t+1..6)]
            exogenous: List[float] = [float(row["I(t)"]), float(row["CHO(t)"])]
            for step in range(1, 7):
                exogenous.append(float(row[f"I(t+{step})"]))
                exogenous.append(float(row[f"CHO(t+{step})"]))

            # Real targets annotated in the dataset (ground truth at +30 minutes)
            ground_truth_glucose = float(row["G(t+6)"]) if "G(t+6)" in row else None
            ground_truth_class = int(float(row["RiskClass(t+6)"])) if "RiskClass(t+6)" in row else None

            records.append({
                "step_index": idx,
                "glucose_history": glucose_history,
                "exogenous_inputs": exogenous,
                "current_glucose": glucose_history[-1],
                "current_cho": exogenous[1],
                "current_insulin": exogenous[0],
                # I(t+1..t+6) of the same row: the simulated insulin pump sends it with the reading.
                "next_insulin": exogenous[2::2],
                "ground_truth_glucose": ground_truth_glucose,
                "ground_truth_class": ground_truth_class,
            })

    return records


def send_http_prediction(
    endpoint_url: str,
    payload: Dict[str, Any],
    local_client: Optional[Any] = None,
    insecure: bool = False,
    timeout: float = 10.0
) -> Tuple[int, Dict[str, Any], float]:
    """
    Send the REST request POST /predict to the Kubernetes or local endpoint
    and return the HTTP code, the JSON response payload and the latency in milliseconds.
    """
    if local_client is not None:
        start_time = time.perf_counter()
        resp = local_client.post("/predict", json=payload)
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        return (resp.status_code, data, elapsed_ms)

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "CGM-Sensor-Simulator/1.0",
            "Accept": "application/json"
        },
        method="POST"
    )

    context = None
    if endpoint_url.startswith("https"):
        context = ssl.create_default_context()
        if insecure:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

    start_time = time.perf_counter()
    try:
        with urllib.request.urlopen(req, context=context, timeout=timeout) as resp:
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            resp_data = json.loads(resp.read().decode("utf-8"))
            return (resp.status, resp_data, elapsed_ms)
    except urllib.error.HTTPError as err:
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        try:
            err_data = json.loads(err.read().decode("utf-8"))
        except Exception:
            err_data = {"detail": str(err)}
        return (err.code, err_data, elapsed_ms)
    except Exception as err:
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        return (0, {"error": str(err)}, elapsed_ms)


OUTCOME_CODES = (
    "PROCEED_REGULAR",
    "PROCEED_WITH_WARNING",
    "RISK_OF_HYPOGLYCEMIA",
    "RISK_OF_HYPERGLYCEMIA",
)


@dataclass
class StreamStats:
    """Streaming counters, summarised in the final report."""

    total_records: int
    successful_requests: int = 0
    total_latency_ms: float = 0.0
    absolute_errors: List[float] = field(default_factory=list)
    outcome_counts: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(OUTCOME_CODES, 0))


def _resolve_stream_csv(csv_path: Optional[Path], data_dir: Path, patient_id: str, split: str) -> Path:
    """The explicit CSV if it exists, otherwise the patient's CSV in the dataset; exits if missing."""
    if csv_path is not None and csv_path.exists():
        return csv_path
    try:
        return ohio_csv_path(data_dir, patient_id, split)
    except FileNotFoundError as exc:
        print(f"[!] ERROR: {exc}", file=sys.stderr)
        print("    Check that the dataset is present or pass a path with --csv.", file=sys.stderr)
        sys.exit(1)


def _print_stream_header(
    patient_id: str, csv_file: Path, endpoint: str, local: bool, steps: int, delay: float, diet_limit: float
) -> None:
    mode_label = "In-Memory TestClient (Local ONNX)" if local else f"Remote HTTP ({endpoint})"
    print("=" * 80)
    print("CGM SENSOR SIMULATOR (Continuous Glucose Monitor) — OhioT1DM Replay")
    print("=" * 80)
    print(f"Patient ID:            {patient_id}")
    print(f"Dataset file:          {csv_file}")
    print(f"Execution mode:        {mode_label}")
    print(f"Steps to simulate:     {steps if steps > 0 else 'All samples in the file'}")
    print(f"Replay rate:           1 step every {delay:.2f}s (stands for 5 min of real sampling)")
    print(f"Meal limit (demo):     {diet_limit:.2f} a.u. (Hovorka absorption rate)")
    print("=" * 80)


def _open_local_client():
    """In-process ML service: returns (context manager, client); exits if it does not start."""
    try:
        from fastapi.testclient import TestClient
        # Local development mode: the baseline in the repository is not signed (the deploy
        # signs it), so the in-process ML service runs as a "dev" environment.
        os.environ.setdefault("ML_ENV", "dev")
        from app.main import app
        local_ctx = TestClient(app)
        return local_ctx, local_ctx.__enter__()
    except Exception as e:
        print(f"[!] ERROR initialising the local runtime: {e}", file=sys.stderr)
        sys.exit(1)


def _report_prediction(
    rec: Dict[str, Any], resp_data: Dict[str, Any], status_code: int, latency: float,
    diet_limit: float, stats: StreamStats,
) -> None:
    """Update the counters with a successful forecast and print it next to the real value."""
    step = rec["step_index"]
    curr_g_mmol = rec["current_glucose"]
    cho = rec["current_cho"]

    stats.successful_requests += 1
    stats.total_latency_ms += latency

    pred_mmol = resp_data.get("forecasted_glucose_mmol_l", 0.0)
    pred_mgdl = resp_data.get("forecasted_glucose_mg_dl", 0.0)
    risk_cls = resp_data.get("risk_class", "?")
    risk_lbl = resp_data.get("risk_label", "Unknown")

    # Mapping onto the 4 outcomes of the functional specification
    outcome_code, outcome_msg, doctor_flag = map_clinical_to_patient_outcome(pred_mmol, cho, diet_limit)
    stats.outcome_counts[outcome_code] = stats.outcome_counts.get(outcome_code, 0) + 1

    # Error against the next real measurement (ground truth)
    gt_mmol = rec["ground_truth_glucose"]
    err_str = "N/D"
    if gt_mmol is not None:
        err = abs(pred_mmol - gt_mmol)
        stats.absolute_errors.append(err)
        err_str = f"{err:.2f} mmol/L ({err * MMOL_TO_MGDL:.0f} mg/dL)"

    flag_icon = " [DOCTOR FLAG]" if doctor_flag else ""

    print(f"--- [Step {step:03d} | +{step * 5:03d} min] "
          f"Glucose: {curr_g_mmol * MMOL_TO_MGDL:5.1f} mg/dL ({curr_g_mmol:4.2f} mmol/L) | "
          f"CHO absorption: {cho:4.2f} (Hovorka a.u.) | Insulin: {rec['current_insulin']:3.1f}U ---")
    print(f"  HTTP {status_code} in {latency:5.1f} ms | "
          f"+30m forecast: {pred_mgdl:5.1f} mg/dL ({pred_mmol:4.2f} mmol/L) | "
          f"Class: {risk_cls} ({risk_lbl})")
    print(f"  Patient outcome: {outcome_code}{flag_icon}")
    print(f"  -> {outcome_msg}")
    if gt_mmol is not None:
        print(f"  Comparison with ground truth: {gt_mmol * MMOL_TO_MGDL:5.1f} mg/dL | Deviation |Err|: {err_str}")
    print()


def _report_failure(step: int, status_code: int, resp_data: Any, endpoint: str) -> bool:
    """Print the error; True if the service is unreachable and streaming must stop."""
    print(f"[!] [Step {step:03d}] HTTP ERROR {status_code} from {endpoint}: {resp_data}")
    if "WinError 10061" in str(resp_data) or "Connection refused" in str(resp_data):
        print("    Hint: the server or cluster does not seem to be running. Use the '--local' flag to run the simulation locally.", file=sys.stderr)
        return True
    return False


def _fetch_metrics(local_client, endpoint: str, insecure: bool) -> Optional[Dict[str, Any]]:
    """GET /metrics telemetry (RF18, RNF01, RNF05, RNF06) from the local client or the remote endpoint."""
    if local_client is not None:
        try:
            m_res = local_client.get("/metrics")
            if m_res.status_code == 200:
                return m_res.json()
        except Exception as exc:
            print(f"[!] /metrics telemetry not available (local client): {exc}", file=sys.stderr)
        return None
    metrics_url = endpoint.rsplit("/", 1)[0] + "/metrics"
    try:
        req = urllib.request.Request(metrics_url, headers={"User-Agent": "CGM-Simulator-Client/1.0"})
        ctx = ssl._create_unverified_context() if insecure else ssl.create_default_context()
        with urllib.request.urlopen(req, context=ctx, timeout=3.0) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[!] /metrics telemetry not available: {exc}", file=sys.stderr)
    return None


def _print_stream_report(stats: StreamStats) -> None:
    total, ok = stats.total_records, stats.successful_requests
    print("=" * 80)
    print("CGM SENSOR SIMULATION FINAL REPORT")
    print("=" * 80)
    print(f"Samples sent successfully:      {ok}/{total} "
          f"({(ok / total * 100.0) if total else 0:.1f}%)")
    if ok > 0:
        avg_lat = stats.total_latency_ms / ok
        print(f"Average inference latency:      {avg_lat:.2f} ms (contractual SLA: <= 1000 ms)")
    if stats.absolute_errors:
        mae_mmol = sum(stats.absolute_errors) / len(stats.absolute_errors)
        print(f"Mean Absolute Error (MAE):      {mae_mmol:.3f} mmol/L ({mae_mmol * MMOL_TO_MGDL:.1f} mg/dL)")
    print("\nDistribution of the 4 patient outcomes generated:")
    for code, count in stats.outcome_counts.items():
        pct = (count / ok * 100.0) if ok else 0.0
        print(f"  - {code:25s}: {count:3d} ({pct:5.1f}%)")
    print("=" * 80)


def _print_metrics(metrics_data: Dict[str, Any], local: bool) -> None:
    print("\n" + "-" * 80)
    print("SERVICE MONITORING TELEMETRY (GET /metrics — RF18 / RNF01):")
    print(f"  * Instance / Pod ID:          {metrics_data.get('instance_id', 'N/A')}")
    if not local:
        print("  [!] MULTI-POD NOTE (Kubernetes): GET /metrics queries the single pod")
        print("      selected by the Service/Ingress. With 3 replicas, the counters reflect")
        print("      the pod-local telemetry of the given instance (not aggregated cluster-wide).")
        print("      The counters also reset when that pod restarts.")
    print(f"  * Web process uptime:         {metrics_data.get('uptime_seconds', 0):.1f} s")
    print(f"  * Service health status:      {metrics_data.get('service_status', 'N/A')}")
    print(f"  * Total predictions served:   {metrics_data.get('total_predictions', 0)}")
    print(f"  * Failed predictions (errors):{metrics_data.get('failed_predictions', 0)}")
    print(f"  * Error rate:                 {metrics_data.get('error_rate', 0.0):.2f}% (SLA: <= 0.5%)")
    print(f"  * Average process latency:    {metrics_data.get('avg_process_latency_ms', 0):.2f} ms")
    print(f"  * Maximum process peak:       {metrics_data.get('max_process_latency_ms', 0):.2f} ms")
    print(f"  * SLA compliance (<= 1.0 s):  {metrics_data.get('sla_compliance_rate', 0):.1f}%")
    print(f"  * 7-class distribution:       {metrics_data.get('risk_class_distribution')}")
    print("-" * 80)


def simulate_cgm_stream(
    patient_id: str,
    data_dir: Path,
    split: str,
    endpoint: str,
    steps: int,
    delay: float,
    diet_limit: float,
    insecure: bool,
    local: bool,
    csv_path: Optional[Path] = None
) -> None:
    """
    Run the CGM sensor time streaming loop.
    """
    csv_file = _resolve_stream_csv(csv_path, data_dir, patient_id, split)
    _print_stream_header(patient_id, csv_file, endpoint, local, steps, delay, diet_limit)

    records = load_patient_records(csv_file, max_steps=steps)
    stats = StreamStats(total_records=len(records))
    print(f"[+] Loaded {stats.total_records} time samples. Starting the stream...\n")

    local_ctx, local_client = _open_local_client() if local else (None, None)
    metrics_data = None
    try:
        for rec in records:
            # Payload following the Pydantic contract of /predict
            payload = {
                "patient_id": f"patient_{patient_id}",
                "glucose_history": rec["glucose_history"],
                "exogenous_inputs": rec["exogenous_inputs"]
            }
            status_code, resp_data, latency = send_http_prediction(
                endpoint, payload, local_client=local_client, insecure=insecure
            )
            if status_code == 200:
                _report_prediction(rec, resp_data, status_code, latency, diet_limit, stats)
            elif _report_failure(rec["step_index"], status_code, resp_data, endpoint):
                break
            if delay > 0:
                time.sleep(delay)
    except KeyboardInterrupt:
        print("\n[!] Simulation interrupted by the user.")
    finally:
        # Telemetry read before releasing the local session
        metrics_data = _fetch_metrics(local_client, endpoint, insecure)
        if local_ctx is not None:
            local_ctx.__exit__(None, None, None)

    _print_stream_report(stats)
    if metrics_data:
        _print_metrics(metrics_data, local)


def _build_ingest_url(endpoint: str) -> str:
    """Derive the internal /api/cgm/ingest URL from a /predict endpoint or from a base URL."""
    url = endpoint.replace("/predict", "/api/cgm/ingest")
    if url == endpoint and not url.endswith("/ingest"):
        url = endpoint.rstrip("/") + "/api/cgm/ingest"
    return url


def _read_error_body(err: urllib.error.HTTPError) -> str:
    try:
        return err.read().decode("utf-8")
    except Exception as exc:  # pragma: no cover - diagnostic only
        return str(exc)


def _print_ingest_error(status_code: int, detail: str, ingest_url: str) -> None:
    """Explain the HTTP error and, for 401, how to fix it."""
    print(f"[!] HTTP ERROR {status_code} from {ingest_url}: {detail}", file=sys.stderr)
    if status_code == 401:
        print("    Device token missing, invalid or expired (Authorization: Bearer header).", file=sys.stderr)
        print("    Issue a new one with: make device-token PATIENT=<CODE>", file=sys.stderr)
    elif status_code == 429:
        print("    Send limit exceeded (per address in the gateway or per device): increase --delay.", file=sys.stderr)


# Readings of the last hour carried by every transmission (5-minute step, both ends included).
TRANSMISSION_SAMPLES = 13


def _post_json(url: str, body: Optional[dict], token: str, context, timeout: float) -> Tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body or {}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "CGM-Sensor-Simulator/1.0",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, context=context, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, _read_error_body(err)


def _renewed_token(renew_url: str, token: str, context, timeout: float) -> str:
    """Renew the device token after half of its validity, as a real device does."""
    iat, exp = token_times(token)
    if time.time() < iat + (exp - iat) / 2:
        return token
    status_code, text = _post_json(renew_url, None, token, context, timeout)
    if status_code == 200:
        print("[✓] Device token renewed.")
        return str(json.loads(text)["device_token"])
    print(f"[!] Device token renewal refused (HTTP {status_code}): {text}", file=sys.stderr)
    return token


def _ingest_records(
    ingest_url: str,
    records: List[Dict[str, Any]],
    device_token: str,
    delay: float,
    insecure: bool,
    timeout: float = 5.0,
) -> int:
    """
    Send the samples to /api/cgm/ingest with the device token, like a real CGM device:
    one transmission per reading, each carrying the readings of the last hour (the ones
    already stored are ignored by the worker). Returns 0 if every transmission is accepted.
    """
    context = ssl._create_unverified_context() if insecure else ssl.create_default_context()
    if not ingest_url.startswith("https"):
        context = None
    renew_url = ingest_url.replace("/api/cgm/ingest", "/api/auth/device/renew")
    # Anchored backwards from the last 5-minute slot <= now UTC:
    # avoids future timestamps across midnight and keeps the readings fresh.
    now_utc = datetime.now(timezone.utc)
    end_anchor = now_utc.replace(minute=(now_utc.minute // 5) * 5, second=0, microsecond=0)
    base_time = end_anchor - timedelta(minutes=5 * max(0, len(records) - 1))
    samples = [{
        "glucose_mmol": rec["current_glucose"],
        "insulin_u": rec["current_insulin"],
        # The simulated insulin pump also sends I(t+1..t+6) of the same CSV row.
        "insulin_next_u": rec["next_insulin"],
        "cho_rate": rec["current_cho"],
        "recorded_at": (base_time + timedelta(minutes=5 * idx)).isoformat(),
    } for idx, rec in enumerate(records)]
    ok = 0
    for idx in range(len(samples)):
        window = samples[max(0, idx + 1 - TRANSMISSION_SAMPLES): idx + 1]
        try:
            device_token = _renewed_token(renew_url, device_token, context, timeout)
            status_code, text = _post_json(ingest_url, {"samples": window}, device_token, context, timeout)
        except urllib.error.URLError as err:
            print(f"[!] Network ERROR towards {ingest_url}: {err.reason}", file=sys.stderr)
            print("    The gateway is not reachable: check the cluster and use --endpoint https://localhost.", file=sys.stderr)
            return 1
        # 202 Accepted is the correct response of the asynchronous path
        # CGM queue -> Ingestion Worker -> PostgreSQL.
        if status_code not in (200, 201, 202):
            _print_ingest_error(status_code, text, ingest_url)
            return 1
        ok += 1
        if delay > 0:
            time.sleep(delay)
    print(f"[✓] Ingestion completed on {ingest_url}: {ok}/{len(samples)} samples recorded.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CGM sensor and meal diary simulator for the glucose monitoring API."
    )
    parser.add_argument(
        "--patient",
        type=str,
        default="591",
        help="OhioT1DM patient ID (default: 591, e.g. 540, 544, 552...)"
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Explicit path to a test CSV file (default: looks for the dataset or the fallback sample)"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("Diabetes/GlucoseClassification"),
        help="Main folder holding the patient files"
    )
    parser.add_argument(
        "--split",
        type=str,
        default="testing",
        # Testing only: the Champion is trained on the training CSVs, so replaying them in the
        # cluster would pass them off as new data in the Champion/Challenger comparison (point 4).
        choices=["testing"],
        help="Dataset split to replay: only the replay part of the testing CSV"
    )
    parser.add_argument(
        "--endpoint",
        type=str,
        default="http://localhost/predict",
        help="Inference endpoint URL (default: http://localhost/predict)"
    )
    parser.add_argument(
        "--steps",
        type=int,
        default=10,
        help="Number of consecutive time samples to simulate (default: 10, 0 = the whole file)"
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.3,
        help="Delay in seconds between readings, to show the streaming on screen (default: 0.3)"
    )
    parser.add_argument(
        "--diet-limit",
        type=float,
        default=0.5,
        help="Demo parameter illustrating the meal threshold (default: 0.5 in Hovorka absorption units of the OhioT1DM dataset)"
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip SSL certificate verification when querying the HTTPS endpoint on localhost"
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run inference in-process with the local app (useful for demos without a running cluster)"
    )
    parser.add_argument(
        "--ingest",
        action="store_true",
        help="Send the CGM samples to the SaaS endpoint /api/cgm/ingest instead of /predict"
    )
    parser.add_argument(
        "--device-token",
        type=str,
        default=os.getenv("CGM_DEVICE_TOKEN", ""),
        help="Device token issued by the IAM, sent as Authorization: Bearer to /api/cgm/ingest "
             "(default: the CGM_DEVICE_TOKEN environment variable)"
    )

    args = parser.parse_args()

    # Preliminary check that the data folder exists (only when no explicit --csv file is given)
    if args.csv is None and not args.data_dir.exists():
        print(f"[!] ERROR: the dataset folder '{args.data_dir}' does not exist.", file=sys.stderr)
        print("    Make sure you are in the project root or pass --data-dir or --csv.", file=sys.stderr)
        sys.exit(1)

    if args.ingest:
        ingest_url = _build_ingest_url(args.endpoint)
        if not args.device_token:
            print("[!] ERROR: --ingest requires --device-token (or CGM_DEVICE_TOKEN).", file=sys.stderr)
            print(f"    Issue it with: make device-token PATIENT={args.patient}", file=sys.stderr)
            sys.exit(2)
        try:
            csv_file = args.csv or ohio_csv_path(args.data_dir, args.patient, args.split)
        except FileNotFoundError as exc:
            print(f"[!] ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        records = load_patient_records(csv_file, max_steps=args.steps)
        sys.exit(_ingest_records(ingest_url, records, args.device_token, args.delay, args.insecure))

    simulate_cgm_stream(
        patient_id=args.patient,
        data_dir=args.data_dir,
        split=args.split,
        endpoint=args.endpoint,
        steps=args.steps,
        delay=args.delay,
        diet_limit=args.diet_limit,
        insecure=args.insecure,
        local=args.local,
        csv_path=args.csv
    )


if __name__ == "__main__":
    main()
