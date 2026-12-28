"""
FILE: tests/test_simulate_cgm_ingest.py
PURPOSE: checks that the simulator sends the device token and transmissions with the readings
       of the last hour, renews the token, and handles 401/429 with non-zero exit codes.
"""

import base64
import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def _load_simulator():
    path = Path(__file__).resolve().parent.parent / "scripts" / "simulate_cgm_patient.py"
    spec = importlib.util.spec_from_file_location("simulate_cgm_patient", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sim = _load_simulator()

class _RecordingHandler(BaseHTTPRequestHandler):
    status_code = 202
    response_body = b'{"status": "queued"}'
    captured = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        type(self).captured.append(
            {"path": self.path, "headers": dict(self.headers), "body": raw}
        )
        self.send_response(type(self).status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).response_body)))
        self.end_headers()
        self.wfile.write(type(self).response_body)

    def log_message(self, *args):  # pragma: no cover - silences the test server
        pass


@pytest.fixture()
def fake_server():
    _RecordingHandler.captured = []
    _RecordingHandler.status_code = 202
    _RecordingHandler.response_body = b'{"status": "queued"}'
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, _RecordingHandler
    finally:
        server.shutdown()
        server.server_close()


def test_build_ingest_url_maps_predict_to_internal_endpoint():
    assert sim._build_ingest_url("http://127.0.0.1:8080/predict") == "http://127.0.0.1:8080/api/cgm/ingest"
    assert sim._build_ingest_url("https://localhost/api/cgm/ingest") == "https://localhost/api/cgm/ingest"
    assert sim._build_ingest_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080/api/cgm/ingest"


def _token(iat: float, exp: float) -> str:
    """Unsigned JWT-shaped token: the simulator reads iat/exp only to decide when to renew."""
    claims = base64.urlsafe_b64encode(json.dumps({"iat": iat, "exp": exp}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


FRESH = _token(time.time(), time.time() + 86400)


def _record(i: int) -> dict:
    return {"step_index": i, "current_glucose": 6.0 + i, "current_insulin": 1.0,
            "next_insulin": [1.0, 1.1, 1.2, 1.3, 1.4, 1.5], "current_cho": 0.0}


def test_ingest_sends_device_token_and_last_hour_window(fake_server, capsys):
    server, handler = fake_server
    url = f"http://127.0.0.1:{server.server_port}/api/cgm/ingest"
    records = [_record(i) for i in range(15)]
    rc = sim._ingest_records(url, records, FRESH, delay=0.0, insecure=False)
    assert rc == 0
    assert len(handler.captured) == 15
    first, last = handler.captured[0], handler.captured[-1]
    assert first["path"] == "/api/cgm/ingest"
    assert first["headers"]["Authorization"] == f"Bearer {FRESH}"
    assert len(json.loads(first["body"])["samples"]) == 1
    window = json.loads(last["body"])["samples"]
    # Each transmission carries the readings of the last hour, the newest last.
    assert len(window) == sim.TRANSMISSION_SAMPLES
    assert window[-1]["glucose_mmol"] == 6.0 + 14
    assert window[-1]["insulin_next_u"] == [1.0, 1.1, 1.2, 1.3, 1.4, 1.5]
    times = [s["recorded_at"] for s in window]
    assert times == sorted(times)
    assert "Ingestion completed" in capsys.readouterr().out


def test_token_renewed_after_half_of_its_validity(fake_server):
    server, handler = fake_server
    now = time.time()
    old = _token(now - 3600 * 13, now + 3600 * 11)
    handler.response_body = json.dumps({"device_token": FRESH, "expires_at": "x"}).encode()
    handler.status_code = 200
    url = f"http://127.0.0.1:{server.server_port}/api/cgm/ingest"
    rc = sim._ingest_records(url, [_record(0)], old, delay=0.0, insecure=False)
    assert rc == 0
    assert [r["path"] for r in handler.captured] == ["/api/auth/device/renew", "/api/cgm/ingest"]
    assert handler.captured[0]["headers"]["Authorization"] == f"Bearer {old}"
    assert handler.captured[1]["headers"]["Authorization"] == f"Bearer {FRESH}"


def test_ingest_401_returns_nonzero(fake_server, capsys):
    server, handler = fake_server
    handler.status_code = 401
    handler.response_body = b'{"detail": "Device token invalid or expired."}'
    url = f"http://127.0.0.1:{server.server_port}/api/cgm/ingest"
    rc = sim._ingest_records(url, [_record(0)], FRESH, delay=0.0, insecure=False)
    assert rc != 0
    err = capsys.readouterr().err
    assert "401" in err
    assert "make device-token" in err


def test_ingest_429_prints_rate_limit_hint(fake_server, capsys):
    server, handler = fake_server
    handler.status_code = 429
    handler.response_body = b'{"detail": "Per-device rate limit exceeded."}'
    url = f"http://127.0.0.1:{server.server_port}/api/cgm/ingest"
    rc = sim._ingest_records(url, [_record(0)], FRESH, delay=0.0, insecure=False)
    assert rc != 0
    err = capsys.readouterr().err
    assert "429" in err
    assert "--delay" in err


def test_simulator_replays_only_first_half_of_testing_csv(tmp_path):
    """Point 4: the simulator replays only the replay part; the held-out part stays out."""
    header = [f"G(t-{k})" for k in range(12, 0, -1)] + ["G(t)", "I(t)", "CHO(t)"]
    for k in range(1, 7):
        header += [f"I(t+{k})", f"CHO(t+{k})"]
    header += ["G(t+6)", "RiskClass(t+6)"]
    csv_path = tmp_path / "591-ws-testing(t+30).csv"
    lines = [",".join(header)]
    for i in range(60):
        lines.append(",".join(["6.0"] * 13 + ["1.0", "0.0"] + ["1.0", "0.0"] * 6 + [str(6.0 + i), "4"]))
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    records = sim.load_patient_records(csv_path)
    assert len(records) == 30
    assert records[-1]["ground_truth_glucose"] == 6.0 + 29
