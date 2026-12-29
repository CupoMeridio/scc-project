#!/usr/bin/env python3
"""
FILE: scripts/run_fault_tests.py
PURPOSE: Fault tests of k8s_sla.tex ("Fault tests"), each measured with wrk running in parallel.

For every case the script:
  1. logs in the stress test patients again (the sessions last 15 minutes);
  2. starts wrk with the meal declarations of the stress test (scripts/test_meals.lua, at --rps),
     the device simulator (scripts/stress_tools.py fleet, at --device-rate) and a probe that declares
     a meal every --probe-interval seconds, with its own patients, and records every outcome;
  3. after --before seconds injects the fault and waits until the component is back;
  4. keeps the load for --after seconds more, then stops it and runs the checks of the case.

It measures the time to recovery of the component (from the fault until it is ready again; for
the PostgreSQL primary the time until the standby is promoted, the mean-time to switchover), the
time the service did not answer (from the first to the last failed probe) and the error rate of wrk
and of the probe, and compares them with the SLA: 30 minutes at most, 3 minutes on average.

The stress test patients, their device tokens and the raised per-address limits are prepared as in
scripts/run_stress_test.sh fullpath; the limits are restored on exit (also on error or Ctrl-C).
The report goes to evidence/audit_reports/fault_tests_<date>.md, with the raw data in a .json file.

Usage:
    python scripts/run_fault_tests.py                       # every case
    python scripts/run_fault_tests.py --cases pg-primary,queue
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import stress_tools  # noqa: E402
from stress_cluster import (  # noqa: E402
    NS_APP, NS_DATA, NS_IDENTITY, PG_CLUSTER, Limits, ensure_stress_patients, issue_device_tokens, jsonpath,
    kubectl, log, parse_wrk, pg_healthy, pg_status, psql, queue_is_empty, stop_wrk, wait_until, wrk_command,
)
SLA_MAX_OUTAGE_S = 30 * 60
SLA_AVERAGE_OUTAGE_S = 3 * 60
PROBE_PATIENTS = 100


# ---------------------------------------------------------------------------
# Load and probe
# ---------------------------------------------------------------------------

@dataclass
class ProbeResult:
    at: float
    status: str
    latency: float
    outcome: str = ""


@dataclass
class Probe:
    cookies: List[str]
    interval: float
    results: List[ProbeResult] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)

    def run(self) -> None:
        gw = stress_tools.Gateway("https://localhost", insecure=True, timeout=5.0)
        position = 0
        next_at = time.monotonic()
        while not self.stop.is_set():
            cookie = self.cookies[position % len(self.cookies)]
            position += 1
            started = time.monotonic()
            try:
                status, body, _ = gw.post("/api/patient/meals", {"carbs_g": 0.0}, {"Cookie": cookie})
                outcome = ""
                if status == 200:
                    outcome = json.loads(body).get("outcome_code", "")
                self.results.append(ProbeResult(started, str(status), time.monotonic() - started, outcome))
            except Exception as exc:  # timeouts and refused connections are failures of the service
                gw.conn = None
                self.results.append(ProbeResult(started, f"socket:{type(exc).__name__}", time.monotonic() - started))
            next_at += self.interval
            self.stop.wait(max(0.0, next_at - time.monotonic()))

    def summary(self, fault_at: float) -> dict:
        failures = [r for r in self.results if r.status != "200"]
        no_data = [r for r in self.results if r.status == "200" and r.outcome == "NO_RECENT_DATA"]
        downtime = 0.0
        if failures:
            downtime = failures[-1].at - failures[0].at + self.interval
        return {
            "requests": len(self.results),
            "failures": len(failures),
            "error_percent": round(100.0 * len(failures) / len(self.results), 3) if self.results else 0.0,
            "no_recent_data": len(no_data),
            "first_failure_after_fault_s": round(failures[0].at - fault_at, 1) if failures else None,
            "service_downtime_s": round(downtime, 1),
            "statuses": _count(r.status for r in self.results),
        }


def _count(values) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return counts


class Load:
    """wrk with the meal declarations, the device simulator and the probe, for one case."""

    def __init__(self, workdir: Path, cookies: List[str], args: argparse.Namespace) -> None:
        self.workdir = workdir
        self.args = args
        wrk_cookies = cookies[:-PROBE_PATIENTS]
        # LF line ends on every system: wrk reads the file with Lua, which would keep a CR in the cookie.
        (workdir / "cookies.txt").write_text("\n".join(wrk_cookies) + "\n", encoding="utf-8", newline="\n")
        self.probe = Probe(cookies[-PROBE_PATIENTS:], args.probe_interval)
        self.wrk: Optional[subprocess.Popen] = None
        self.fleet: Optional[subprocess.Popen] = None
        self.probe_thread: Optional[threading.Thread] = None

    def start(self, seconds: int) -> None:
        threads, connections = 4, max(8, int(self.args.rps * 2))
        self.wrk_out = open(self.workdir / "wrk.txt", "w", encoding="utf-8")
        self.wrk_name = f"fault-test-wrk-{os.getpid()}"
        cmd = wrk_command(threads, connections, f"{seconds}s", "https://localhost/api/patient/meals",
                          ROOT / "scripts" / "test_meals.lua", self.workdir,
                          ["{workdir}/cookies.txt", str(threads), str(self.args.rps)], name=self.wrk_name)
        self.wrk = subprocess.Popen(cmd, stdout=self.wrk_out, stderr=subprocess.STDOUT)
        # The stop file of the previous case would end the device simulator at once.
        (self.workdir / "fleet.stop").unlink(missing_ok=True)
        self.fleet_log = open(self.workdir / "fleet.log", "w", encoding="utf-8")
        self.fleet = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "stress_tools.py"), "fleet", "--insecure",
             "--tokens", str(self.workdir / "tokens.txt"), "--rate", str(self.args.device_rate),
             "--duration", str(seconds), "--workers", "16", "--summary", str(self.workdir / "fleet.json"),
             "--stop-file", str(self.workdir / "fleet.stop")],
            stdout=self.fleet_log, stderr=subprocess.STDOUT)
        self.probe_thread = threading.Thread(target=self.probe.run, daemon=True)
        self.probe_thread.start()

    def stop(self) -> Tuple[dict, dict]:
        self.probe.stop.set()
        if self.probe_thread:
            self.probe_thread.join(timeout=10)
        if self.wrk:
            stop_wrk(self.wrk, self.wrk_name)
        (self.workdir / "fleet.stop").touch()
        for proc in (self.wrk, self.fleet):
            if proc:
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.wrk_out.close()
        self.fleet_log.close()
        return parse_wrk((self.workdir / "wrk.txt").read_text(encoding="utf-8")), _read_json(self.workdir / "fleet.json")


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Faults
# ---------------------------------------------------------------------------

def pods(ns: str, selector: str) -> List[dict]:
    return json.loads(kubectl("get", "pods", "-n", ns, "-l", selector, "-o", "json"))["items"]


def pod_ready(pod: dict) -> bool:
    if pod["metadata"].get("deletionTimestamp"):
        return False
    return any(c["type"] == "Ready" and c["status"] == "True" for c in pod.get("status", {}).get("conditions", []))


def deployment_ready(ns: str, name: str) -> bool:
    spec = json.loads(kubectl("get", "deployment", name, "-n", ns, "-o", "json"))
    want = spec["spec"].get("replicas", 1)
    status = spec.get("status", {})
    return (status.get("readyReplicas", 0) >= want and status.get("updatedReplicas", 0) >= want
            and status.get("replicas", 0) == want)


def delete_one_pod(ns: str, app: str) -> Tuple[str, str]:
    candidates = [p for p in pods(ns, f"app={app}") if pod_ready(p)]
    if not candidates:
        raise RuntimeError(f"No ready pod of {app}.")
    victim = candidates[0]
    kubectl("delete", "pod", victim["metadata"]["name"], "-n", ns, "--wait=false")
    return victim["metadata"]["name"], victim["spec"].get("nodeName", "")


def new_pod_ready(ns: str, app: str, old_name: str) -> bool:
    current = pods(ns, f"app={app}")
    return any(p["metadata"]["name"] != old_name and pod_ready(p) for p in current) and deployment_ready(
        ns, app)


def pg_sync_standby() -> bool:
    return any(state in ("sync", "quorum") for state in psql("SELECT sync_state FROM pg_stat_replication;").split())


def stress_series_incomplete() -> int:
    """Stress test patients missing at least one of the 11 slots between 60 and 5 minutes ago."""
    sql = (
        "SELECT count(*) FROM patients p WHERE p.patient_code LIKE 'STRESS-%' AND "
        "(SELECT count(*) FROM cgm_readings r WHERE r.patient_id = p.id "
        "AND r.recorded_at > now() - interval '60 minutes' AND r.recorded_at <= now() - interval '5 minutes') < 11;"
    )
    out = psql(sql)
    return int(out) if out.isdigit() else -1


@dataclass
class Case:
    name: str
    title: str
    inject: Callable[["Context"], dict]


@dataclass
class Context:
    args: argparse.Namespace
    workdir: Path
    password: str
    revoked_cookie: str = ""
    stopped_node: str = ""


def _pod_case(ns: str, app: str) -> Callable[[Context], dict]:
    def inject(ctx: Context) -> dict:
        name, node = delete_one_pod(ns, app)
        log(f"Deleted pod {name} (node {node}).")
        recovered = wait_until(lambda: new_pod_ready(ns, app, name), 600, step=1.0)
        return {"deleted": name, "node": node, "component_recovery_s": _round(recovered)}
    return inject


def _round(value: Optional[float]) -> Optional[float]:
    return round(value, 1) if value is not None else None


def inject_pg_primary(ctx: Context) -> dict:
    old = pg_status()["currentPrimary"]
    kubectl("delete", "pod", old, "-n", NS_DATA, "--wait=false")
    log(f"Deleted the PostgreSQL primary {old}.")
    switchover = wait_until(lambda: (lambda s: s.get("currentPrimary") not in (None, old)
                                     and s.get("currentPrimary") == s.get("targetPrimary"))(pg_status()), 600, 0.5)
    new = pg_status().get("currentPrimary")
    healthy = wait_until(pg_healthy, 900, 2.0)
    return {"old_primary": old, "new_primary": new, "switchover_s": _round(switchover),
            "component_recovery_s": _round(switchover),
            "both_instances_ready_after_s": _round((switchover or 0) + healthy if healthy is not None else None)}


def inject_pg_standby(ctx: Context) -> dict:
    status = pg_status()
    primary = status["currentPrimary"]
    standby = [p["metadata"]["name"] for p in pods(NS_DATA, f"cnpg.io/cluster={PG_CLUSTER}")
               if p["metadata"]["name"] != primary and "cnpg.io/instanceName" in p["metadata"].get("labels", {})]
    if not standby:
        raise RuntimeError("No PostgreSQL standby found.")
    kubectl("delete", "pod", standby[0], "-n", NS_DATA, "--wait=false")
    log(f"Deleted the PostgreSQL standby {standby[0]}; primary {primary}.")
    time.sleep(3)
    ready = wait_until(pg_healthy, 900, 2.0)
    sync = wait_until(pg_sync_standby, 300, 1.0)
    return {"standby": standby[0], "primary": primary, "component_recovery_s": _round(ready),
            "synchronous_replication_back_after_s": _round((ready or 0) + sync if sync is not None else None)}


def prepare_revoked_session(ctx: Context) -> None:
    """Session closed with a logout before the fault: it must still be refused after the restart."""
    index = ctx.args.patients
    _, cookie = stress_tools._login_one("https://localhost", True, f"stress-{index:04d}", ctx.password,
                                        "__Host-scc_session")
    gw = stress_tools.Gateway("https://localhost", True, 10.0)
    status, _, _ = gw.post("/api/auth/logout", {}, {"Cookie": cookie})
    if status != 200:
        raise RuntimeError(f"Logout of the revocation check failed (HTTP {status}).")
    ctx.revoked_cookie = cookie


def revoked_session_refused(ctx: Context) -> Tuple[int, int]:
    gw = stress_tools.Gateway("https://localhost", True, 10.0)
    revoked, _, _ = gw.post("/api/patient/meals", {"carbs_g": 0.0}, {"Cookie": ctx.revoked_cookie})
    return revoked, 401


def inject_identity_store(ctx: Context) -> dict:
    before, _ = revoked_session_refused(ctx)
    name, node = delete_one_pod(NS_IDENTITY, "diabetes-redis-identity")
    log(f"Deleted the identity store pod {name} (node {node}).")
    recovered = wait_until(lambda: new_pod_ready(NS_IDENTITY, "diabetes-redis-identity", name), 600, 0.5)
    # The IAM reloads the revocations from PostgreSQL; until then the services refuse the sessions.
    time.sleep(10)
    after, expected = revoked_session_refused(ctx)
    return {"deleted": name, "node": node, "component_recovery_s": _round(recovered),
            "revoked_session_before_fault": before, "revoked_session_after_restart": after,
            "check_passed": before == expected and after == expected}


def inject_queue(ctx: Context) -> dict:
    name, node = delete_one_pod(NS_APP, "diabetes-redis-queue")
    log(f"Deleted the ingestion queue pod {name} (node {node}).")
    recovered = wait_until(lambda: new_pod_ready(NS_APP, "diabetes-redis-queue", name), 600, 0.5)
    return {"deleted": name, "node": node, "component_recovery_s": _round(recovered)}


def check_queue(ctx: Context, result: dict) -> None:
    drained = wait_until(queue_is_empty, 900, 5.0)
    missing = stress_series_incomplete()
    result.update({"queue_drained_after_s": _round(drained), "patients_with_incomplete_series": missing,
                   "check_passed": missing == 0})


def inject_model_repo(ctx: Context) -> dict:
    name, node = delete_one_pod(NS_DATA, "diabetes-model-repo")
    log(f"Deleted the model repository pod {name} (node {node}).")
    recovered = wait_until(lambda: new_pod_ready(NS_DATA, "diabetes-model-repo", name), 600, 0.5)
    return {"deleted": name, "node": node, "component_recovery_s": _round(recovered)}


def _node_of(ns: str, app: str) -> str:
    running = [p for p in pods(ns, f"app={app}") if pod_ready(p)]
    return running[0]["spec"]["nodeName"] if running else ""


def _ready_elsewhere(ns: str, app: str, node: str) -> bool:
    return any(pod_ready(p) and p["spec"].get("nodeName") != node for p in pods(ns, f"app={app}"))


def inject_worker_node(ctx: Context) -> dict:
    node = _node_of(NS_IDENTITY, "diabetes-redis-identity")
    if not node or "control-plane" in node:
        raise RuntimeError(f"The identity store is not on a worker ({node or 'not found'}).")
    queue_node = _node_of(NS_APP, "diabetes-redis-queue")
    repo_node = _node_of(NS_DATA, "diabetes-model-repo")
    pg_primary = pg_status().get("currentPrimary")
    subprocess.run(["docker", "stop", node], check=True, capture_output=True)
    started = time.monotonic()
    log(f"Stopped the worker {node} (queue on {queue_node}, model repository on {repo_node}, PG primary {pg_primary}).")
    identity = wait_until(lambda: _ready_elsewhere(NS_IDENTITY, "diabetes-redis-identity", node), 600, 1.0)
    queue = wait_until(lambda: _ready_elsewhere(NS_APP, "diabetes-redis-queue", node), 600, 1.0)
    single_instances = time.monotonic() - started
    ctx.stopped_node = node
    return {"stopped_node": node, "queue_node": queue_node, "model_repo_node": repo_node,
            "pg_primary_before": pg_primary, "identity_store_elsewhere_after_s": _round(identity),
            "queue_ready_after_s": _round(queue if queue_node == node else 0.0),
            "component_recovery_s": round(single_instances, 1)}


def restart_worker_node(ctx: Context, result: dict) -> None:
    node = ctx.stopped_node
    if not node:
        return
    subprocess.run(["docker", "start", node], check=False, capture_output=True)
    back = wait_until(lambda: "True" in jsonpath("node", node, "", '{.status.conditions[?(@.type=="Ready")].status}'),
                      600, 2.0)
    pg = wait_until(pg_healthy, 900, 3.0)
    result.update({"node_ready_again_after_s": _round(back), "pg_both_ready_after_restart_s": _round(pg),
                   "pg_primary_after": pg_status().get("currentPrimary")})
    ctx.stopped_node = ""


def _model_repo(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["kubectl", "exec", "-n", NS_DATA, "deploy/diabetes-model-repo", "--",
                           "python", "-m", "saas_app.model_repo", *args],
                          capture_output=True, text=True, timeout=120, check=False)


def _versions() -> Tuple[str, str, bool]:
    """(version in service, version awaiting promotion or "", whether the latter passed the gate)."""
    active, pending, passed = "", "", False
    for line in _model_repo("versions").stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "*":
            active = parts[1]
        elif len(parts) >= 2 and parts[0] == "?":
            pending, passed = parts[1], "gate passed" in line
    return active, pending, passed


def _served_versions() -> List[str]:
    """Model version loaded by every ready prediction pod, from the line it logs at startup."""
    served = []
    for pod in pods(NS_APP, "app=diabetes-forecasting-api"):
        if pod_ready(pod):
            out = kubectl("logs", "-n", NS_APP, pod["metadata"]["name"], check=False)
            found = re.findall(r"loaded: version (\S+)", out)
            served.append(found[-1] if found else "unknown")
    return sorted(served)


def _rolling_update(label: str) -> float:
    kubectl("rollout", "restart", "deployment/diabetes-forecasting-api", "-n", NS_APP)
    started = time.monotonic()
    log(f"Rolling update of the prediction service started ({label}).")
    kubectl("rollout", "status", "deployment/diabetes-forecasting-api", "-n", NS_APP, "--timeout=600s", timeout=620)
    return round(time.monotonic() - started, 1)


def inject_rolling_update(ctx: Context) -> dict:
    """
    Promotion of the version awaiting in the model repository and rolling update, then rollback to
    the previous version and a second rolling update. A version that did not pass the gate is
    promoted only with --promote-reason, as the administrator would do. Without a version
    awaiting, the pods are restarted with the version in service.
    """
    active, pending, passed = _versions()
    result: dict = {"version_before": active, "version_promoted": pending, "gate_passed": passed}
    reason = ctx.args.promote_reason.strip()
    if not pending or not (passed or reason):
        why = "no version awaiting promotion" if not pending else "gate not passed and no --promote-reason"
        log(f"[!] Restart with the version in service only: {why}.")
        result["component_recovery_s"] = _rolling_update("same version")
        result["served_after"] = _served_versions()
        return result
    promote = ["promote", "--to", pending] + ([] if passed else ["--force", "--reason", reason])
    out = _model_repo(*promote)
    if out.returncode != 0:
        raise RuntimeError(f"Promotion refused: {out.stderr.strip() or out.stdout.strip()}")
    promotion_s = _rolling_update(f"{active} -> {pending}")
    served_promoted = _served_versions()
    out = _model_repo("rollback")
    if out.returncode != 0:
        raise RuntimeError(f"Rollback refused: {out.stderr.strip() or out.stdout.strip()}")
    rollback_s = _rolling_update(f"rollback {pending} -> {active}")
    served_rollback = _served_versions()
    result.update({
        "promotion_rollout_s": promotion_s, "served_after_promotion": served_promoted,
        "rollback_rollout_s": rollback_s, "served_after_rollback": served_rollback,
        "version_after": _versions()[0],
        "component_recovery_s": max(promotion_s, rollback_s),
        "check_passed": bool(served_promoted) and set(served_promoted) == {pending}
        and bool(served_rollback) and set(served_rollback) == {active},
    })
    return result


CASES: Dict[str, Case] = {c.name: c for c in (
    Case("ml-pod", "Deletion of a prediction service pod", _pod_case(NS_APP, "diabetes-forecasting-api")),
    Case("patient-pod", "Deletion of a patient service pod", _pod_case(NS_APP, "diabetes-patient-api")),
    Case("iam-pod", "Deletion of an IAM pod", _pod_case(NS_IDENTITY, "diabetes-iam-api")),
    Case("pg-primary", "Deletion of the PostgreSQL primary", inject_pg_primary),
    Case("pg-standby", "Deletion of the PostgreSQL standby", inject_pg_standby),
    Case("identity-store", "Deletion of the identity store pod", inject_identity_store),
    Case("queue", "Deletion of the ingestion queue pod", inject_queue),
    Case("model-repo", "Deletion of the model repository pod", inject_model_repo),
    Case("worker-node", "Stop of the worker node with the identity store", inject_worker_node),
    Case("rolling-update", "Promotion and rollback of a model version (rolling updates)", inject_rolling_update),
)}


def run_case(case: Case, ctx: Context) -> dict:
    log(f"=== {case.title} ===")
    cookies_path = ctx.workdir / "all_cookies.txt"
    if stress_tools.cmd_login(argparse.Namespace(
            endpoint="https://localhost", insecure=True, count=ctx.args.patients - 1, password=ctx.password,
            password_stdin=False, cookie_name="__Host-scc_session", parallel=8, out=str(cookies_path))) != 0:
        raise RuntimeError("Login of the stress test patients failed.")
    cookies = cookies_path.read_text(encoding="utf-8").split()
    if case.name == "identity-store":
        prepare_revoked_session(ctx)
    load = Load(ctx.workdir, cookies, ctx.args)
    load.start(seconds=3600)
    time.sleep(ctx.args.before)
    fault_at = time.monotonic()
    fault_utc = datetime.now(timezone.utc).isoformat()
    try:
        result = case.inject(ctx)
    except Exception as exc:
        result = {"error": str(exc)}
        log(f"[!] {exc}")
    # The load continues after the recovery, so that the probe sees the service answering again. After
    # the queue fault every device must transmit again (one transmission per device per minute at the
    # default rate) before the series are checked.
    time.sleep(max(ctx.args.after, 75) if case.name == "queue" else ctx.args.after)
    if case.name == "worker-node":
        restart_worker_node(ctx, result)
    probe = load.probe.summary(fault_at)
    wrk, fleet = load.stop()
    if case.name == "queue":
        check_queue(ctx, result)
    recovery = result.get("component_recovery_s")
    outage = max(probe["service_downtime_s"], 0.0)
    result.update({
        "case": case.name, "title": case.title, "fault_at_utc": fault_utc, "probe": probe, "wrk": wrk,
        "fleet": {k: fleet.get(k) for k in ("sent", "accepted", "achieved_per_min", "error_percent", "status")},
        "within_sla_max": (recovery or 0) <= SLA_MAX_OUTAGE_S and outage <= SLA_MAX_OUTAGE_S,
    })
    log(f"{case.name}: component back after {recovery} s, service downtime {outage} s, "
        f"probe errors {probe['failures']}/{probe['requests']}, wrk errors {wrk['error_percent']} %, "
        f"connections closed by the gateway {wrk['socket_read_write']}.")
    return result


def write_report(results: List[dict], args: argparse.Namespace) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    out_dir = ROOT / "evidence" / "audit_reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"fault_tests_{ts}.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    outages = [r["probe"]["service_downtime_s"] for r in results if "probe" in r]
    lines = [
        "# Fault tests", "",
        f"Date (UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}  ",
        f"Load during every case: wrk at {args.rps} meals/s over {args.patients - 1 - PROBE_PATIENTS} test patients, "
        f"device simulator at {args.device_rate} transmissions/min, probe every {args.probe_interval} s over "
        f"{PROBE_PATIENTS} other patients; fault after {args.before} s, load kept {args.after} s after the recovery.  ",
        "Per-address limits of the gateway and of the IAM login raised during the tests; per-user and per-device "
        "limits unchanged.  ",
        "wrk errors: responses other than 2xx, refused connections and timeouts. Connections closed by the "
        "gateway: idle keepalive connections closed, after the requests in progress, when the gateway reloads "
        "its configuration because a pod behind it changed; wrk sends the next request on a new connection.", "",
        "| Case | Component back (s) | Service downtime (s) | Probe errors | wrk errors | "
        "Connections closed by the gateway | Check |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        probe = r.get("probe", {})
        check = r.get("check_passed")
        lines.append(
            f"| {r.get('title', r.get('case'))} | {r.get('component_recovery_s')} | "
            f"{probe.get('service_downtime_s')} | {probe.get('failures')}/{probe.get('requests')} | "
            f"{r.get('wrk', {}).get('error_percent')} % | "
            f"{r.get('wrk', {}).get('socket_read_write')} | "
            f"{'' if check is None else ('passed' if check else 'FAILED')}{' ' + r['error'] if 'error' in r else ''} |")
    if outages:
        lines += ["", f"Longest service downtime: {max(outages):.1f} s (SLA: at most {SLA_MAX_OUTAGE_S} s); "
                      f"average over the cases: {sum(outages) / len(outages):.1f} s (SLA: {SLA_AVERAGE_OUTAGE_S} s)."]
    lines += ["", "## Details", ""]
    for r in results:
        lines += [f"### {r.get('title', r.get('case'))}", "", "```json", json.dumps(r, indent=2), "```", ""]
    path = out_dir / f"fault_tests_{ts}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Fault tests of the SLA with wrk running in parallel.")
    parser.add_argument("--cases", default=",".join(CASES), help=f"Comma-separated, among: {', '.join(CASES)}.")
    parser.add_argument("--patients", type=int, default=1000)
    parser.add_argument("--rps", type=float, default=30.0, help="Meal declarations per second of wrk.")
    # Below what the ingestion worker stores per minute on the test machine, so that the queue does
    # not grow during the cases and every case starts from an empty queue.
    parser.add_argument("--device-rate", type=float, default=1000.0, help="Device transmissions per minute.")
    parser.add_argument("--probe-interval", type=float, default=0.5)
    parser.add_argument("--before", type=int, default=15)
    parser.add_argument("--after", type=int, default=30)
    parser.add_argument("--promote-reason", default=os.getenv("PROMOTE_REASON", ""),
                        help="Reason for promoting, in the rolling-update case, a version that did not pass the gate.")
    args = parser.parse_args()
    names = [n.strip() for n in args.cases.split(",") if n.strip()]
    unknown = [n for n in names if n not in CASES]
    if unknown:
        parser.error(f"unknown cases: {', '.join(unknown)}")

    limits = Limits()
    # SIGTERM stops the run like Ctrl-C: the cluster is restored and the cases already run are reported.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    results: List[dict] = []
    ctx: Optional[Context] = None
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        os.chmod(workdir, 0o755)  # readable by the wrk container when Docker runs it
        try:
            password = ensure_stress_patients(args.patients)
            tokens = workdir / "tokens.txt"
            issue_device_tokens(tokens, args.patients)
            limits.relax()
            log("First transmission of every device (the readings of the last hour)...")
            subprocess.run([sys.executable, str(ROOT / "scripts" / "stress_tools.py"), "fleet", "--insecure",
                            "--once", "--tokens", str(tokens)], check=False)
            if wait_until(queue_is_empty, 900, 5.0) is None:
                log("[!] The ingestion queue is not empty after 15 minutes.")
            ctx = Context(args=args, workdir=workdir, password=password)
            for name in names:
                results.append(run_case(CASES[name], ctx))
                # Every case starts from a healthy cluster.
                wait_until(pg_healthy, 900, 3.0)
                wait_until(queue_is_empty, 900, 5.0)
        except KeyboardInterrupt:
            log("Interrupted.")
        finally:
            if ctx is not None and ctx.stopped_node:
                restart_worker_node(ctx, {})
            limits.restore()
    if results:
        path = write_report(results, args)
        log(f"Report saved in {path}")
    return 0 if results and all(
        "error" not in r and r.get("within_sla_max") and r.get("check_passed", True) for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
