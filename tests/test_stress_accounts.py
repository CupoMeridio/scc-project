"""Test patients of the stress test: creation, realignment, login, device tokens and the host tools."""

import sys
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from saas_app.auth import read_device_token
from saas_app.schemas import CgmIngestRequest
from saas_app.stress_accounts import ensure_stress_accounts

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import stress_tools  # noqa: E402


def test_stress_patients_created_realigned_and_logged_in(saas_env):
    saas_app, session_local, _, _ = saas_env
    with session_local() as db:
        assert ensure_stress_accounts(db, 3, "StressPw-2026-first!") == 3
    with session_local() as db:
        # A later run creates only the missing ones and realigns the password of the others.
        assert ensure_stress_accounts(db, 4, "StressPw-2026-second!") == 1

    with TestClient(saas_app) as client:
        old = client.post("/api/auth/login", json={"username": "stress-0002", "password": "StressPw-2026-first!"})
        assert old.status_code == 401
        ok = client.post("/api/auth/login", json={"username": "stress-0004", "password": "StressPw-2026-second!"})
        assert ok.status_code == 200
        assert ok.json()["user"]["must_change_password"] is False
        # The meal is a real one: the patient has consent and a doctor.
        meal = client.post("/api/patient/meals", json={"carbs_g": 0.0})
        assert meal.status_code == 200
        assert meal.json()["outcome_code"] == "NO_RECENT_DATA"

    # The test patients are excluded from the center statistics.
    from saas_app.models import User
    with session_local() as db:
        users = db.query(User).filter(User.username.like("stress-%")).all()
        assert users and all(u.is_test_account for u in users)


def test_device_tokens_for_the_test_prefix_only(saas_env, capsys):
    _, session_local, _, _ = saas_env
    with session_local() as db:
        ensure_stress_accounts(db, 2, "StressPw-2026-first!")
    from saas_app import device_cli

    assert device_cli.main(["token", "--test-prefix", "STRESS-"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert [line.split()[1] for line in lines] == ["STRESS-0001", "STRESS-0002"]
    claims = read_device_token(lines[0].split()[2])
    assert claims is not None and claims["pcd"] == "STRESS-0001"
    assert device_cli.main(["token", "--test-prefix", "NOBODY-"]) == 1


def test_fleet_window_is_the_last_hour_and_stable():
    fleet = stress_tools.Fleet([("STRESS-0001", "t"), ("STRESS-0002", "t")], series=[])
    now = datetime(2026, 12, 28, 10, 7, 30, tzinfo=timezone.utc)
    window = fleet.window(1, now)
    CgmIngestRequest(samples=window)
    assert len(window) == 13
    assert window[-1]["recorded_at"] == "2026-12-28T10:05:00+00:00"
    assert window[0]["recorded_at"] == "2026-12-28T09:05:00+00:00"
    # The same slot always carries the same reading, so the worker ignores the repeated ones.
    later = fleet.window(1, datetime(2026, 12, 28, 10, 9, 59, tzinfo=timezone.utc))
    assert later == window


def test_tokens_file_parsing(tmp_path):
    path = tmp_path / "tokens.txt"
    path.write_text("noise\nDEVICE_TOKEN STRESS-0001 aaa.bbb.ccc\nDEVICE_TOKEN STRESS-0002 ddd.eee.fff\n")
    assert stress_tools._read_tokens(path) == [("STRESS-0001", "aaa.bbb.ccc"), ("STRESS-0002", "ddd.eee.fff")]


def test_wrk_output_parsed_with_socket_errors_and_meal_counts():
    import stress_cluster

    raw = """Running 1m test @ https://localhost/api/patient/meals
  5280 requests in 1.00m, 2.10MB read
  Socket errors: connect 2, read 60, write 1, timeout 3
  Non-2xx or 3xx responses: 4
Requests/sec:     87.95
MEALS forecasts=5270 no_recent_data=0 rate_limited=0 other_errors=4
LATENCY_MS mean=95.2 p50=80.1 p95=210.4 p99=480.9
"""
    result = stress_cluster.parse_wrk(raw)
    assert result["requests"] == 5280 and result["rps"] == 87.95
    assert result["socket_errors"] == 66 and result["non_2xx"] == 4
    # Refused and timed-out requests are added to the completed ones.
    assert result["total"] == 5285
    # Connections closed by the gateway (read and write errors) are not failed requests.
    assert result["socket_read_write"] == 61
    assert result["error_percent"] == round(100 * 9 / 5285, 3)
    assert result["meals"]["rate_limited"] == 0 and result["latency_ms"]["p99"] == 480.9
