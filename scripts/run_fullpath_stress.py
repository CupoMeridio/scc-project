#!/usr/bin/env python3
"""
FILE: scripts/run_fullpath_stress.py
PURPOSE: Stress test of the complete path of a meal declaration (k8s_sla.tex, "Plan of the stress
test"), on Linux (run_stress_test.sh fullpath, make stress-test-full) and on Windows
(run_stress_test.ps1 -TargetHost fullpath).

    gateway (TLS, rate limit, identity check) -> patient service -> prediction service -> PostgreSQL

  1. --patients test patients (default 1,000) are created or realigned by the seed Job;
  2. the IAM issues the tokens of their devices and the device simulator sends one transmission per
     device, so that every patient has the readings of the last hour; the test waits until the
     ingestion queue is empty;
  3. the patients are logged in just before the test;
  4. wrk sends real meal declarations with the cookie of one patient after the other
     (scripts/test_meals.lua) at --rps (default 88/s, about 5.6 meals per patient per minute, below
     the per-user limit of 6), while the device simulator sends --device-rate transmissions per
     minute (default 10,000, the worst case of the SLA);
  5. the warm-up of --warmup seconds raises the load in four steps (25, 50, 75 and 100 % of --rps),
     as the load of the day grows from the start of the service window, so that the autoscaler adds
     the replicas for the load before the measure; the measured run then lasts --duration seconds
     (at least 60) at --rps.

The per-user and per-device limits stay active. The per-address limits of the gateway and the
per-address login limit of the IAM are raised during the test, because every request comes from
this computer, and restored on exit; the exception is written in the report. During the run the
replicas chosen by the autoscaler are recorded.

The report goes to evidence/audit_reports/wrk_fullpath_<date>.txt. Exit code 0 only if every
acceptance criterion of the SLA (k8s_sla.tex, table "Acceptance criteria") is met.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import stress_cluster as sc  # noqa: E402
import stress_tools  # noqa: E402

GATEWAY = "https://localhost"
MEALS_URL = f"{GATEWAY}/api/patient/meals"
TARGET_RPS_SLA = 5000 / 60
P99_SLA_MS = 1000.0
ERROR_SLA_PERCENT = 0.5


def remove_gateway_auth() -> dict:
    """Comparison measure: the patient-auth Policy is removed from the /api/patient route."""
    vsr = json.loads(sc.kubectl("get", "virtualserverroute", "patient-api", "-n", sc.NS_APP, "-o", "json"))
    for r_idx, sub in enumerate(vsr["spec"]["subroutes"]):
        if sub.get("path") == "/api/patient":
            for p_idx, pol in enumerate(sub.get("policies", [])):
                if pol.get("name") == "patient-auth":
                    sc.kubectl("patch", "virtualserverroute", "patient-api", "-n", sc.NS_APP, "--type=json", "-p",
                               json.dumps([{"op": "remove", "path": f"/spec/subroutes/{r_idx}/policies/{p_idx}"}]))
                    return {"route": r_idx, "policy": p_idx}
    raise RuntimeError("Policy patient-auth not referenced by the route /api/patient.")


def restore_gateway_auth(where: dict) -> None:
    sc.kubectl("patch", "virtualserverroute", "patient-api", "-n", sc.NS_APP, "--type=json", "-p",
               json.dumps([{"op": "add", "path": f"/spec/subroutes/{where['route']}/policies/{where['policy']}",
                            "value": {"name": "patient-auth", "namespace": sc.NS_DMZ}}]), check=False)
    sc.log("Policy patient-auth restored on the route /api/patient.")


def run_wrk(args: argparse.Namespace, workdir: Path, seconds: int, first: int, rps: Optional[float] = None) -> str:
    cmd = sc.wrk_command(args.threads, args.connections, f"{seconds}s", MEALS_URL,
                         ROOT / "scripts" / "test_meals.lua", workdir,
                         ["{workdir}/cookies.txt", str(args.threads), str(rps or args.rps), str(first)])
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    return result.stdout + result.stderr


def main() -> int:
    parser = argparse.ArgumentParser(description="Stress test of the complete path with wrk.")
    parser.add_argument("--patients", type=int, default=1000)
    parser.add_argument("--rps", type=float, default=88.0, help="Target meal declarations per second.")
    parser.add_argument("--device-rate", type=float, default=10000.0,
                        help="Device transmissions per minute during the test (0: no device simulator, to "
                             "measure the meal declarations alone).")
    parser.add_argument("--duration", type=int, default=60, help="Measured run, seconds (at least 60).")
    parser.add_argument("--warmup", type=int, default=120,
                        help="Warm-up in four rising steps, seconds in total (not measured).")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--connections", type=int, default=200,
                        help="Enough to keep the target rate while each request waits (rate x latency).")
    parser.add_argument("--no-gateway-auth", action="store_true",
                        help="Comparison measure without the IAM check at the gateway.")
    args = parser.parse_args()
    if args.duration < 60:
        parser.error("the measured run lasts at least 60 s (k8s_sla.tex)")
    # One patient in twenty is kept for the requests that wrk repeats (scripts/test_meals.lua).
    per_patient = args.rps * 60 / (args.patients * 0.95)
    if per_patient >= 6:
        parser.error(f"{per_patient:.1f} meals per patient per minute would exceed the per-user limit of 6")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    report_dir = ROOT / "evidence" / "audit_reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"wrk_fullpath_{ts}.txt"
    limits = sc.Limits()
    auth_removed = None
    fleet = hpa = None
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    lines = []

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        os.chmod(workdir, 0o755)  # readable by the wrk container when Docker runs it
        try:
            password = sc.ensure_stress_patients(args.patients)
            tokens = workdir / "tokens.txt"
            sc.issue_device_tokens(tokens, args.patients)
            limits.relax()
            if args.no_gateway_auth:
                auth_removed = remove_gateway_auth()
            sc.log("Device simulator: one transmission per device (the readings of the last hour)...")
            subprocess.run([sys.executable, str(ROOT / "scripts" / "stress_tools.py"), "fleet", "--insecure",
                            "--once", "--tokens", str(tokens)], check=False)
            drained = sc.wait_until(sc.queue_is_empty, 900, 5.0)
            if drained is None:
                raise RuntimeError("The ingestion queue is not empty after 15 minutes.")
            sc.log(f"Ingestion queue empty after {drained:.0f} s: the readings of every patient are stored.")
            sc.log(f"Login of the {args.patients} stress test patients...")
            if stress_tools.cmd_login(argparse.Namespace(
                    endpoint=GATEWAY, insecure=True, count=args.patients, password=password, password_stdin=False,
                    cookie_name="__Host-scc_session", parallel=8, out=str(workdir / "cookies.txt"))) != 0:
                raise RuntimeError("Login of the stress test patients failed.")

            lines += [
                "=== wrk Stress Test Report: complete path ===",
                f"Date (UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
                f"Path: {MEALS_URL} (gateway TLS + rate limit + IAM check, patient service, prediction service, "
                "PostgreSQL)",
                f"wrk: -t{args.threads} -c{args.connections}, warm-up {args.warmup} s, measured run {args.duration} s, "
                f"target {args.rps} meals/s",
                f"Test patients: {args.patients} logged in, one cookie after the other (scripts/test_meals.lua), "
                f"{per_patient:.1f} meals per patient per minute (per-user limit 6/min active)",
                (f"Device simulator in parallel: {args.device_rate:.0f} transmissions/min of 13 samples from "
                 f"{args.patients} devices (per-device limit 60/min active)" if args.device_rate > 0 else
                 "Device simulator: off during the run (meal declarations alone)"),
                f"Rate limit exception (every request comes from this computer): {limits.describe()}",
                "IAM check at the gateway: " + ("REMOVED for the comparison measure" if auth_removed else "active"),
                "--- Deployments and autoscaler (pre-run) ---",
                sc.kubectl("get", "deployment", "-n", sc.NS_APP, "-o", "wide", check=False),
                sc.kubectl("get", "hpa", "-A", check=False),
            ]

            step_seconds = max(args.warmup // 4, 10)
            seconds_total = 4 * step_seconds + args.duration + 15
            fleet_log = open(workdir / "fleet.log", "w", encoding="utf-8")
            if args.device_rate > 0:
                fleet = subprocess.Popen(
                    [sys.executable, str(ROOT / "scripts" / "stress_tools.py"), "fleet", "--insecure", "--tokens",
                     str(tokens), "--rate", str(args.device_rate), "--duration", str(seconds_total),
                     "--summary", str(workdir / "fleet.json")], stdout=fleet_log, stderr=subprocess.STDOUT)
            hpa_log = open(workdir / "hpa.log", "w", encoding="utf-8")
            hpa = subprocess.Popen(["kubectl", "get", "hpa", "-A", "-w"], stdout=hpa_log, stderr=subprocess.STDOUT)

            # test_meals.lua sends the requests on a fixed schedule of --rps per second in total.
            # Every run continues the rotation of the patients after the requests of the previous ones,
            # with ten more per thread for those in progress or skipped when wrk stopped.
            first = 0
            for share in (0.25, 0.5, 0.75, 1.0):
                step_rps = round(args.rps * share, 2)
                sc.log(f"Warm-up {step_seconds} s at {step_rps} req/s...")
                warm = sc.parse_wrk(run_wrk(args, workdir, step_seconds, first, step_rps))
                first += warm["total"] + 10 * args.threads
                lines.append(f"--- Warm-up step (not measured), {step_seconds} s at {step_rps} req/s: "
                             f"{warm['rps']} req/s, meals {warm['meals']}, latency {warm['latency_ms']} ---")
            lines.append(f"--- Measured run: {args.duration} s at {args.rps} req/s ---")
            sc.log(f"Measured run {args.duration} s at {args.rps} req/s...")
            raw = run_wrk(args, workdir, args.duration, first)
            print(raw)
            lines.append(raw)
            if fleet:
                fleet.wait(timeout=seconds_total + 60)
            fleet_log.close()
            hpa.terminate()
            hpa.wait(timeout=10)
            hpa_log.close()
            fleet_summary = (json.loads((workdir / "fleet.json").read_text(encoding="utf-8"))
                             if args.device_rate > 0 else {})
            lines += ["--- Device simulator during the test ---", (workdir / "fleet.log").read_text(encoding="utf-8"),
                      json.dumps(fleet_summary, indent=2),
                      "--- Autoscaler timeline (kubectl get hpa -w) ---", (workdir / "hpa.log").read_text(encoding="utf-8"),
                      "--- Pods and resources (post-run) ---",
                      sc.kubectl("get", "pods", "-n", sc.NS_APP, "-o", "wide", check=False),
                      sc.kubectl("top", "pods", "-n", sc.NS_APP, check=False),
                      sc.kubectl("top", "pods", "-n", sc.NS_DATA, check=False),
                      sc.kubectl("top", "nodes", check=False)]
            result = sc.parse_wrk(raw)
        finally:
            for proc in (fleet, hpa):
                if proc and proc.poll() is None:
                    proc.terminate()
            if auth_removed:
                restore_gateway_auth(auth_removed)
            limits.restore()

    meals = result["meals"]
    latency = result["latency_ms"]
    checks = [
        ("Throughput", f"{result['rps']:.2f} req/s", f">= {TARGET_RPS_SLA:.2f} req/s (5,000/min)",
         result["rps"] >= TARGET_RPS_SLA),
        ("p99 latency", f"{latency.get('p99', 0):.1f} ms (p95 {latency.get('p95', 0):.1f}, mean "
         f"{latency.get('mean', 0):.1f})", f"<= {P99_SLA_MS:.0f} ms", 0 < latency.get("p99", 0) <= P99_SLA_MS),
        ("Error rate", f"{result['error_percent']:.2f} % ({result['socket_read_write']} connections closed by "
         f"the gateway at its reloads, not counted)", f"<= {ERROR_SLA_PERCENT:.2f} %",
         result["error_percent"] <= ERROR_SLA_PERCENT),
        ("Per-user limits", f"{meals.get('rate_limited', '?')} meals refused with 429", "0 (load below 6/min per patient)",
         meals.get("rate_limited", 1) == 0),
        ("Real forecasts", f"{meals.get('no_recent_data', '?')} meals without recent readings",
         "0 (every request reaches the model)", meals.get("no_recent_data", 1) == 0),
        ("Device load", f"{fleet_summary.get('achieved_per_min')}/min, errors {fleet_summary.get('error_percent')} %, "
         f"p99 {fleet_summary.get('latency_ms', {}).get('p99')} ms",
         f">= 95 % of {args.device_rate:.0f}/min, errors <= 0.50 %",
         fleet_summary.get("achieved_per_min", 0) >= 0.95 * args.device_rate
         and fleet_summary.get("error_percent", 100) <= 0.5),
    ]
    if args.device_rate <= 0:
        checks = checks[:-1]
    validation = ["", "=== SLA validation (k8s_sla.tex, acceptance criteria) ==="]
    for idx, (name, value, objective, ok) in enumerate(checks, start=1):
        validation.append(f" {idx}. {name:<16} {value}  (objective {objective}) ... {'PASS' if ok else 'FAIL'}")
    passed = all(ok for *_, ok in checks)
    validation.append("OUTCOME: " + ("all the acceptance criteria are met." if passed
                                     else "at least one acceptance criterion is not met."))
    validation.append("The ingestion worker keeps storing the queued transmissions after the test "
                      "(kubectl logs -n app deploy/diabetes-ingestion-worker --tail=5).")
    print("\n".join(validation))
    report_path.write_text("\n".join(lines + validation) + "\n", encoding="utf-8")
    sc.log(f"Report saved in {report_path}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
