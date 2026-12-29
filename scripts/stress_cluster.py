"""
FILE: scripts/stress_cluster.py
PURPOSE: Cluster-side preparation shared by the complete-path stress test (run_fullpath_stress.py)
and the fault tests (run_fault_tests.py), on Linux and on Windows alike.

  - the stress test patients, created or realigned by the seed Job with the password of the Secret
    `stress-test-secrets` (generated at the first run);
  - the tokens of their devices, issued by the IAM inside one of its pods;
  - the per-address limits of the gateway and of the IAM login, raised for the test because every
    request comes from this computer, and restored afterwards (per-user and per-device limits are
    never changed);
  - the state of the ingestion queue and of PostgreSQL;
  - the wrk command: the local binary if present, otherwise the williamyeh/wrk image with the host
    network (on Docker Desktop for Windows: Settings > Resources > Network > Enable host networking).
"""

import base64
import json
import secrets
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
NS_APP, NS_DMZ, NS_IDENTITY, NS_DATA = "app", "dmz", "identity", "data"
PG_CLUSTER = "diabetes-pg"
STRESS_CODE_PREFIX = "STRESS-"


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def kubectl(*args: str, check: bool = True, timeout: float = 120, stdin: Optional[str] = None) -> str:
    result = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=timeout, input=stdin,
                            encoding="utf-8")
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def jsonpath(kind: str, name: str, ns: str, path: str) -> str:
    scope = ["-n", ns] if ns else []
    return kubectl("get", kind, name, *scope, "-o", f"jsonpath={path}", check=False)


def wait_until(predicate: Callable[[], bool], timeout: float, step: float = 1.0) -> Optional[float]:
    """Seconds until predicate() is true, or None after timeout."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        try:
            if predicate():
                return time.monotonic() - started
        except Exception:
            pass
        time.sleep(step)
    return None


class Limits:
    """Per-address limits of the gateway and of the IAM login, raised for the test."""

    POLICIES = {
        "api-rate-limit": ("rateLimit", {"rate": "1000r/s", "burst": 1000}),
        "api-conn-limit": ("connectionLimit", {"connections": 1000}),
        "login-rate-limit": ("rateLimit", {"rate": "6000r/m", "burst": 1000}),
        "login-conn-limit": ("connectionLimit", {"connections": 100}),
    }

    def __init__(self) -> None:
        self.original: Dict[str, dict] = {}

    def describe(self) -> str:
        parts = []
        for name, (section, value) in self.POLICIES.items():
            before = self.original.get(name, {}).get(section, {})
            parts.append(f"{name} {before} -> {value}")
        return "; ".join(parts) + "; IAM login limit per address off"

    def relax(self) -> None:
        for name, (section, value) in self.POLICIES.items():
            spec = json.loads(kubectl("get", "policies.k8s.nginx.org", name, "-n", NS_DMZ, "-o", "json"))["spec"]
            self.original[name] = {section: spec[section]}
            kubectl("patch", "policies.k8s.nginx.org", name, "-n", NS_DMZ, "--type=merge",
                    "-p", json.dumps({"spec": {section: value}}))
        kubectl("set", "env", "-n", NS_IDENTITY, "deployment/diabetes-iam-api", "LOGIN_RATE_LIMIT_PER_MIN=0")
        kubectl("rollout", "status", "-n", NS_IDENTITY, "deployment/diabetes-iam-api", "--timeout=300s", timeout=320)
        time.sleep(3)  # NGINX (F5) configuration reload
        log("Per-address limits of the gateway and of the IAM login raised (per-user and per-device limits unchanged).")

    def restore(self) -> None:
        if not self.original:
            return
        for name, spec in self.original.items():
            kubectl("patch", "policies.k8s.nginx.org", name, "-n", NS_DMZ, "--type=merge",
                    "-p", json.dumps({"spec": spec}), check=False)
        kubectl("set", "env", "-n", NS_IDENTITY, "deployment/diabetes-iam-api", "LOGIN_RATE_LIMIT_PER_MIN-",
                check=False)
        kubectl("rollout", "status", "-n", NS_IDENTITY, "deployment/diabetes-iam-api", "--timeout=300s",
                check=False, timeout=320)
        self.original = {}
        log("Per-address limits restored.")


def ensure_stress_patients(count: int) -> str:
    """Create or realign the stress test patients through the seed Job; returns their password."""
    def secret_value(key: str) -> str:
        raw = jsonpath("secret", "stress-test-secrets", NS_DATA, "{.data." + key + "}")
        return base64.b64decode(raw).decode() if raw else ""

    password = secret_value("STRESS_PATIENT_PASSWORD") or secrets.token_urlsafe(18)
    if secret_value("STRESS_PATIENTS") != str(count):
        manifest = kubectl("create", "secret", "generic", "stress-test-secrets", "-n", NS_DATA,
                           f"--from-literal=STRESS_PATIENTS={count}",
                           f"--from-literal=STRESS_PATIENT_PASSWORD={password}",
                           "--dry-run=client", "-o", "yaml")
        kubectl("apply", "-f", "-", stdin=manifest)
    image = jsonpath("deployment", "diabetes-iam-api", NS_IDENTITY, "{.spec.template.spec.containers[0].image}")
    job = (ROOT / "k8s" / "seed-job.yaml").read_text(encoding="utf-8")
    job = "\n".join(f"{line.split('image:')[0]}image: {image}" if "image: diabetes-saas-api:" in line else line
                    for line in job.splitlines())
    log(f"Seed Job: {count} stress test patients with a CGM device (image {image})...")
    kubectl("delete", "job", "diabetes-saas-seed", "-n", NS_DATA, "--ignore-not-found", check=False)
    kubectl("apply", "-f", "-", stdin=job)
    kubectl("wait", "--for=condition=complete", "job/diabetes-saas-seed", "-n", NS_DATA, "--timeout=900s",
            timeout=920)
    for line in kubectl("logs", "job/diabetes-saas-seed", "-n", NS_DATA, check=False).splitlines():
        if "Stress test patients" in line:
            log(line.split("] ", 1)[-1])
    return password


def issue_device_tokens(path: Path, count: int) -> None:
    """Tokens of the devices of the first `count` stress test patients, issued by the IAM."""
    out = kubectl("exec", "-n", NS_IDENTITY, "deploy/diabetes-iam-api", "--",
                  "python", "-m", "saas_app.device_cli", "token", "--test-prefix", STRESS_CODE_PREFIX, timeout=600)
    lines = [line for line in out.splitlines() if line.startswith("DEVICE_TOKEN ")][:count]
    if len(lines) < count:
        raise RuntimeError(f"The IAM issued {len(lines)} device tokens instead of {count}.")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    log(f"{len(lines)} device tokens issued by the IAM.")


def queue_is_empty() -> bool:
    """The worker credentials may only read the queue with LRANGE: the check is whether its first
    element exists."""
    out = kubectl("exec", "-n", NS_APP, "deploy/diabetes-redis-queue", "-c", "redis", "--", "sh", "-c",
                  'REDISCLI_AUTH="$REDIS_QUEUE_WORKER_PASSWORD" redis-cli --no-auth-warning --user queue_worker '
                  '--tls --cacert /etc/internal-ca/ca.crt -h 127.0.0.1 LRANGE cgm:ingest:queue 0 0',
                  check=False)
    return out == ""


def pg_status() -> dict:
    return json.loads(kubectl("get", "clusters.postgresql.cnpg.io", PG_CLUSTER, "-n", NS_DATA, "-o", "json"))["status"]


def pg_healthy() -> bool:
    status = pg_status()
    return status.get("readyInstances", 0) >= 2 and status.get("currentPrimary") == status.get("targetPrimary")


def psql(sql: str) -> str:
    primary = jsonpath("clusters.postgresql.cnpg.io", PG_CLUSTER, NS_DATA, "{.status.currentPrimary}")
    return kubectl("exec", "-n", NS_DATA, primary, "-c", "postgres", "--",
                   "psql", "-U", "postgres", "-d", "diabetes_saas", "-Atc", sql, check=False)


def wrk_command(threads: int, connections: int, duration: str, url: str, lua: Path, workdir: Path,
                lua_args: List[str], timeout: str = "10s", name: str = "") -> List[str]:
    """wrk with the Lua script `lua` and the files of `workdir`; `lua_args` may name files of
    `workdir` with the placeholder {workdir}. The timeout of a request is 10 s instead of the 2 s of
    wrk, so that the latency distribution shows the real values above the SLA instead of timeouts.
    When wrk runs in Docker, `name` names the container, so that stop_wrk can stop it."""
    common = [f"-t{threads}", f"-c{connections}", f"-d{duration}", f"--timeout={timeout}", "--latency"]
    if shutil.which("wrk"):
        args = [a.replace("{workdir}", str(workdir)) for a in lua_args]
        return ["wrk", *common, "-s", str(lua), url, "--", *args]
    args = [a.replace("{workdir}", "/stress") for a in lua_args]
    return ["docker", "run", "--rm", "--network", "host", *(["--name", name] if name else []),
            "-v", f"{workdir}:/stress:ro", "-v", f"{lua.parent}:/scripts:ro",
            "williamyeh/wrk", *common, "-s", f"/scripts/{lua.name}", url, "--", *args]


def stop_wrk(proc: subprocess.Popen, name: str) -> None:
    """Stop wrk before its duration, so that it prints its summary: SIGINT to wrk, sent with
    `docker kill` when wrk runs in Docker (also on Windows, where a process cannot get a SIGINT)."""
    if proc.poll() is not None:
        return
    if proc.args[0] == "docker":
        subprocess.run(["docker", "kill", "--signal=INT", name], capture_output=True, check=False)
    else:
        proc.send_signal(signal.SIGINT)


def parse_wrk(text: str) -> dict:
    """Requests, errors and the extra lines printed by test_meals.lua."""
    result = {"requests": 0, "non_2xx": 0, "socket_errors": 0, "socket_connect": 0, "socket_timeout": 0,
              "socket_read_write": 0, "rps": 0.0, "meals": {}, "latency_ms": {}}
    for line in text.splitlines():
        stripped = line.strip()
        parts = stripped.split()
        if "requests in" in stripped and parts and parts[0].isdigit():
            result["requests"] = int(parts[0])
        elif stripped.startswith("Non-2xx or 3xx responses:"):
            result["non_2xx"] = int(parts[-1])
        elif stripped.startswith("Socket errors:"):
            numbers = {parts[i]: int(parts[i + 1].strip(",")) for i in range(2, len(parts) - 1, 2)}
            result["socket_errors"] = sum(numbers.values())
            result["socket_connect"] = numbers.get("connect", 0)
            result["socket_timeout"] = numbers.get("timeout", 0)
            result["socket_read_write"] = numbers.get("read", 0) + numbers.get("write", 0)
        elif stripped.startswith("Requests/sec:"):
            result["rps"] = float(parts[-1])
        elif stripped.startswith("MEALS "):
            result["meals"] = {k: int(v) for k, v in (p.split("=") for p in parts[1:])}
        elif stripped.startswith("LATENCY_MS "):
            result["latency_ms"] = {k: float(v) for k, v in (p.split("=") for p in parts[1:])}
    # Timed-out and refused requests are not among the completed ones: they are added to the total.
    # Read and write errors are connections closed by the gateway: every reload of its configuration (a
    # pod added or removed behind it) closes the idle keepalive connections, after finishing the
    # requests in progress, and wrk sends the next request on a new connection. They are reported
    # apart and are not failed requests.
    total = result["requests"] + result["socket_connect"] + result["socket_timeout"]
    errors = result["non_2xx"] + result["socket_connect"] + result["socket_timeout"]
    result["total"] = total
    result["error_percent"] = round(100.0 * errors / total, 3) if total else 0.0
    return result
