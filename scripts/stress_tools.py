#!/usr/bin/env python3
"""
FILE: scripts/stress_tools.py
PURPOSE: Host-side helpers of the stress test (scripts/run_stress_test.sh fullpath).

    login  logs in the stress test patients (stress-0001 ...) through the gateway and writes one
           `Cookie:` value per line, which the Lua script of wrk uses in turn;
    fleet  simulates the CGM devices of those patients: each transmission carries the readings of
           the last hour (13 samples on the 5-minute slots up to now), at the total rate requested
           (10,000 transmissions per minute in the worst case of the SLA), through the gateway with
           the device tokens issued by the IAM. It writes a JSON summary of what it measured.

The glucose values come from the replay part of the OhioT1DM testing series when the dataset is present
(patient i replays series i mod 12 from its own offset), otherwise from a synthetic curve: the
stress test measures the load, not the forecasts.
"""

import argparse
import http.client
import json
import math
import signal
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

TRANSMISSION_SAMPLES = 13
SLOT = timedelta(minutes=5)
OHIO_PATIENTS = ("540", "544", "552", "559", "563", "567", "570", "575", "584", "588", "591", "596")


class Gateway:
    """One persistent HTTPS connection to the gateway (keep-alive, like a device or a browser)."""

    def __init__(self, endpoint: str, insecure: bool, timeout: float) -> None:
        parts = urlsplit(endpoint)
        self.host = parts.hostname or "localhost"
        self.port = parts.port or 443
        self.timeout = timeout
        self.context = ssl._create_unverified_context() if insecure else ssl.create_default_context()
        self.conn: Optional[http.client.HTTPSConnection] = None
        self.last_headers: List[Tuple[str, str]] = []

    def post(self, path: str, body: dict, headers: Dict[str, str]) -> Tuple[int, bytes, Dict[str, str]]:
        data = json.dumps(body).encode("utf-8")
        all_headers = {"Content-Type": "application/json", **headers}
        for attempt in (1, 2):
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                        context=self.context)
            try:
                self.conn.request("POST", path, body=data, headers=all_headers)
                resp = self.conn.getresponse()
                payload = resp.read()
                self.last_headers = resp.getheaders()
                return resp.status, payload, {k.lower(): v for k, v in self.last_headers}
            except (http.client.HTTPException, OSError):
                self.conn.close()
                self.conn = None
                if attempt == 2:
                    raise
        raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------

def _session_cookie(raw_headers: List[Tuple[str, str]], name: str) -> str:
    for key, value in raw_headers:
        if key.lower() == "set-cookie" and value.startswith(name + "="):
            return value.split(";", 1)[0]
    return ""


def _login_one(endpoint: str, insecure: bool, username: str, password: str, cookie_name: str) -> Tuple[str, str]:
    """Log in one patient; a refusal by a limit (429) or a moment without a ready IAM (502, 503) is
    retried after a pause, like a user trying again."""
    gw = Gateway(endpoint, insecure, timeout=30.0)
    body = {"username": username, "password": password}
    last = ""
    for attempt in range(8):
        try:
            status, _, _ = gw.post("/api/auth/login", body, {})
        except (OSError, http.client.HTTPException) as exc:
            last = f"!{type(exc).__name__}"
            time.sleep(1 + attempt)
            continue
        raw_headers = gw.last_headers
        if status == 200:
            if gw.conn is not None:
                gw.conn.close()
            return username, _session_cookie(raw_headers, cookie_name)
        last = f"!HTTP {status}"
        if status not in (429, 502, 503):
            break
        time.sleep(1 + attempt)
    if gw.conn is not None:
        gw.conn.close()
    return username, last


def cmd_login(args: argparse.Namespace) -> int:
    password = sys.stdin.readline().strip() if args.password_stdin else args.password
    if not password:
        print("[-] The password of the stress test patients is missing.", file=sys.stderr)
        return 1
    usernames = [f"stress-{i:04d}" for i in range(1, args.count + 1)]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        results = list(pool.map(lambda u: _login_one(args.endpoint, args.insecure, u, password, args.cookie_name),
                                usernames))
    failed = [(u, c) for u, c in results if not c or c.startswith("!")]
    if failed:
        print(f"[-] {len(failed)} logins failed, e.g. {failed[0][0]}: {failed[0][1] or 'no session cookie'}",
              file=sys.stderr)
        return 1
    # LF line ends on every system: wrk reads the file with Lua, which would keep a CR in the cookie.
    Path(args.out).write_text("\n".join(c for _, c in results) + "\n", encoding="utf-8", newline="\n")
    print(f"[✓] {len(results)} stress test patients logged in in {time.monotonic() - started:.1f} s.")
    return 0


# ---------------------------------------------------------------------------
# fleet
# ---------------------------------------------------------------------------

def _load_series(data_dir: Path) -> List[List[Dict[str, float]]]:
    """Readings of the OhioT1DM replay series, or an empty list if the dataset is missing."""
    try:
        from common.dataset_split import ohio_csv_path
        from simulate_cgm_patient import load_patient_records
    except ImportError:
        return []
    series = []
    for code in OHIO_PATIENTS:
        try:
            records = load_patient_records(ohio_csv_path(data_dir, code, "testing"), max_steps=3000)
        except (FileNotFoundError, OSError):
            continue
        series.append([{
            "glucose_mmol": max(1.0, min(35.0, r["current_glucose"])),
            "insulin_u": max(0.0, r["current_insulin"]),
            "insulin_next_u": [max(0.0, v) for v in r["next_insulin"]],
            "cho_rate": max(0.0, min(15.0, r["current_cho"])),
        } for r in records])
    return series


def _synthetic(slot_index: int, device_index: int) -> Dict[str, float]:
    phase = (slot_index + device_index * 7) / 36.0
    return {"glucose_mmol": round(7.0 + 2.5 * math.sin(phase), 2), "insulin_u": 0.0,
            "insulin_next_u": [0.0] * 6, "cho_rate": 0.0}


class Fleet:
    def __init__(self, tokens: List[Tuple[str, str]], series: List[List[Dict[str, float]]]) -> None:
        self.tokens = tokens
        self.series = series
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.status: Dict[str, int] = {}
        self.latencies: List[float] = []
        self.sent = 0

    def window(self, device_index: int, now: datetime) -> List[dict]:
        """The 13 readings of the last hour, on the 5-minute slots up to now, always the same values
        for the same slot: a reading sent again is identical and the worker ignores it."""
        last = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        samples = []
        for back in range(TRANSMISSION_SAMPLES - 1, -1, -1):
            slot_time = last - back * SLOT
            slot_index = int(slot_time.timestamp() // 300)
            if self.series:
                rows = self.series[device_index % len(self.series)]
                reading = dict(rows[(slot_index + device_index * 37) % len(rows)])
            else:
                reading = _synthetic(slot_index, device_index)
            reading["recorded_at"] = slot_time.isoformat()
            samples.append(reading)
        return samples

    def record(self, status: str, latency: Optional[float]) -> None:
        with self.lock:
            self.sent += 1
            self.status[status] = self.status.get(status, 0) + 1
            if latency is not None:
                self.latencies.append(latency)


def _fleet_worker(fleet: Fleet, worker: int, workers: int, gw: Gateway, interval: float,
                  deadline: float, once: bool) -> None:
    # The worker sends for the devices worker, worker+workers, ... in turn, one transmission
    # every `interval` seconds: the workers together reach the requested total rate.
    devices = list(range(worker, len(fleet.tokens), workers))
    if not devices:
        return
    next_at = time.monotonic() + (worker / workers) * interval
    position = 0
    while not fleet.stop.is_set():
        if once and position >= len(devices):
            return
        now_mono = time.monotonic()
        if not once:
            if now_mono >= deadline:
                return
            if next_at > now_mono and fleet.stop.wait(next_at - now_mono):
                return
            next_at += interval
        device_index = devices[position % len(devices)]
        position += 1
        code, token = fleet.tokens[device_index]
        body = {"samples": fleet.window(device_index, datetime.now(timezone.utc))}
        started = time.monotonic()
        try:
            status, _, _ = gw.post("/api/cgm/ingest", body, {"Authorization": f"Bearer {token}"})
            fleet.record(str(status), time.monotonic() - started)
        except (OSError, http.client.HTTPException) as exc:
            fleet.record(f"socket:{type(exc).__name__}", None)


def _percentile(sorted_values: List[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, math.ceil(q * len(sorted_values)) - 1))
    return sorted_values[idx]


def _read_tokens(path: Path) -> List[Tuple[str, str]]:
    tokens = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "DEVICE_TOKEN":
            tokens.append((parts[1], parts[2]))
    return tokens


def cmd_fleet(args: argparse.Namespace) -> int:
    tokens = _read_tokens(Path(args.tokens))
    if not tokens:
        print(f"[-] No device token in {args.tokens}.", file=sys.stderr)
        return 1
    series = _load_series(Path(args.data_dir))
    fleet = Fleet(tokens, series)
    workers = min(args.workers, len(tokens))
    per_worker_rate = (args.rate / 60.0) / workers
    interval = 1.0 / per_worker_rate if per_worker_rate > 0 else 1.0
    gateways = [Gateway(args.endpoint, args.insecure, args.timeout) for _ in range(workers)]
    started_at = datetime.now(timezone.utc)
    started = time.monotonic()
    deadline = started + args.duration
    threads = [threading.Thread(target=_fleet_worker,
                                args=(fleet, w, workers, gateways[w], interval, deadline, args.once),
                                daemon=True) for w in range(workers)]
    # SIGINT or SIGTERM end the simulation early, with the summary of what was sent.
    signal.signal(signal.SIGINT, lambda *_: fleet.stop.set())
    signal.signal(signal.SIGTERM, lambda *_: fleet.stop.set())
    for t in threads:
        t.start()
    stop_file = Path(args.stop_file) if args.stop_file else None
    for t in threads:
        while t.is_alive():
            # The stop file ends the simulation early on every system (Windows has no SIGINT to send).
            if stop_file is not None and stop_file.exists():
                fleet.stop.set()
            t.join(timeout=0.5)
    elapsed = time.monotonic() - started
    latencies = sorted(fleet.latencies)
    accepted = fleet.status.get("202", 0) + fleet.status.get("201", 0)
    summary = {
        "started_at": started_at.isoformat(),
        "devices": len(tokens),
        "series": "OhioT1DM replay" if series else "synthetic",
        "target_per_min": 0 if args.once else args.rate,
        "elapsed_s": round(elapsed, 1),
        "sent": fleet.sent,
        "accepted": accepted,
        "achieved_per_min": round(fleet.sent / elapsed * 60, 1) if elapsed > 0 else 0,
        "status": fleet.status,
        "error_percent": round(100.0 * (fleet.sent - accepted) / fleet.sent, 3) if fleet.sent else 0.0,
        "latency_ms": {
            "mean": round(1000 * sum(latencies) / len(latencies), 1) if latencies else 0.0,
            "p50": round(1000 * _percentile(latencies, 0.50), 1),
            "p95": round(1000 * _percentile(latencies, 0.95), 1),
            "p99": round(1000 * _percentile(latencies, 0.99), 1),
        },
    }
    if args.summary:
        Path(args.summary).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"[fleet] {summary['sent']} transmissions in {summary['elapsed_s']} s "
          f"({summary['achieved_per_min']}/min), accepted {accepted}, statuses {fleet.status}, "
          f"p99 {summary['latency_ms']['p99']} ms")
    return 0 if fleet.sent and accepted == fleet.sent else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Host-side helpers of the stress test.")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="Log in the stress test patients and write their cookies.")
    login.add_argument("--endpoint", default="https://localhost")
    login.add_argument("--insecure", action="store_true", help="Accept the self-signed demo certificate.")
    login.add_argument("--count", type=int, default=1000)
    login.add_argument("--password", default="")
    login.add_argument("--password-stdin", action="store_true", help="Read the password from stdin.")
    login.add_argument("--cookie-name", default="__Host-scc_session")
    login.add_argument("--parallel", type=int, default=8)
    login.add_argument("--out", required=True, help="File with one Cookie value per line.")

    fleet = sub.add_parser("fleet", help="Simulate the CGM devices of the stress test patients.")
    fleet.add_argument("--endpoint", default="https://localhost")
    fleet.add_argument("--insecure", action="store_true")
    fleet.add_argument("--tokens", required=True, help="Output of device_cli token (DEVICE_TOKEN lines).")
    fleet.add_argument("--rate", type=float, default=10000.0, help="Transmissions per minute in total.")
    fleet.add_argument("--duration", type=float, default=90.0, help="Seconds.")
    fleet.add_argument("--once", action="store_true", help="One transmission per device, as fast as possible.")
    # Each worker waits for its answer: 128 keep 167 transmissions/s up to about 750 ms of latency.
    fleet.add_argument("--workers", type=int, default=128)
    fleet.add_argument("--timeout", type=float, default=10.0)
    fleet.add_argument("--data-dir", default=str(PROJECT_ROOT / "Diabetes" / "GlucoseClassification"))
    fleet.add_argument("--summary", default="", help="JSON file for the summary.")
    fleet.add_argument("--stop-file", default="", help="The simulation ends early when this file exists.")

    args = parser.parse_args()
    return cmd_login(args) if args.command == "login" else cmd_fleet(args)


if __name__ == "__main__":
    sys.exit(main())
