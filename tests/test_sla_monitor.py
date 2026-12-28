"""SLA monitor: measures, session renewal and alerts, with a simulated gateway and repository."""

import base64
import json
import time

import httpx

from saas_app import sla_monitor as sm


def _token(iat: float, exp: float) -> str:
    """Unsigned JWT-shaped token: the monitor reads iat/exp only to decide when to renew."""
    claims = base64.urlsafe_b64encode(json.dumps({"iat": iat, "exp": exp}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


class Gateway:
    """Fake gateway: login, refresh, meals and samples, with programmable responses."""

    def __init__(self):
        self.meal_codes = []          # codes returned for the next meals (then 200)
        self.ingested = []
        self.meals = []
        self.logins = 0
        self.refreshes = 0
        self.renewals = 0
        self.device_token = _token(time.time(), time.time() + 86400)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/auth/login":
            self.logins += 1
            return httpx.Response(200, json={"user": {"username": "sla-monitor"}})
        if path == "/api/auth/refresh":
            self.refreshes += 1
            return httpx.Response(200, json={"status": "refreshed"})
        if path == "/api/patient/meals":
            self.meals.append(json.loads(request.content))
            code = self.meal_codes.pop(0) if self.meal_codes else 200
            if code == 200:
                return httpx.Response(200, json={"outcome_code": "PROCEED_REGULAR"})
            return httpx.Response(code, json={"detail": "error"})
        if path == "/api/cgm/ingest":
            assert request.headers["Authorization"] == f"Bearer {self.device_token}"
            self.ingested.append(json.loads(request.content))
            return httpx.Response(202, json={"status": "queued"})
        if path == "/api/auth/device/renew":
            assert request.headers["Authorization"] == f"Bearer {self.device_token}"
            self.renewals += 1
            self.device_token = _token(time.time(), time.time() + 86400)
            return httpx.Response(200, json={"device_token": self.device_token, "expires_at": "x"})
        return httpx.Response(404)


def _monitor(report=None):
    gw = Gateway()
    measures, alerts = [], []

    def repo_handler(request):
        return httpx.Response(200, json=report) if report else httpx.Response(404)

    monitor = sm.SlaMonitor(
        httpx.Client(base_url="https://gateway", transport=httpx.MockTransport(gw.handler)),
        httpx.Client(base_url="https://repo", transport=httpx.MockTransport(repo_handler)),
        measures.append, lambda key, msg: alerts.append(key),
        username="sla-monitor", password="pw", device_token=gw.device_token,
    )
    return monitor, gw, measures, alerts


def test_forecast_and_ingest_measures_and_session_renewal():
    monitor, gw, measures, alerts = _monitor()
    ok = monitor.check_forecast()
    assert ok.kind == "forecast" and ok.ok and ok.latency_ms is not None
    # No carbohydrates: the test meals do not accumulate absorption in the model input.
    assert gw.meals == [{"carbs_g": 0.0}]

    # Access token expired: the monitor renews the session and repeats the request.
    gw.meal_codes = [401]
    assert monitor.check_forecast().ok and gw.refreshes == 1

    # One transmission with the readings of the last hour.
    ingest = monitor.check_ingest()
    assert ingest.ok and len(gw.ingested) == 1
    times = [s["recorded_at"] for s in gw.ingested[0]["samples"]]
    assert times == sorted(times) and len(set(times)) == sm.HISTORY_SAMPLES
    assert gw.renewals == 0

    # After half of its validity the device token is renewed before the transmission.
    now = time.time()
    gw.device_token = monitor.device_token.token = _token(now - 3600 * 13, now + 3600 * 11)
    assert monitor.check_ingest().ok and gw.renewals == 1
    assert alerts == []


def test_alert_after_consecutive_failures_then_recovery():
    monitor, gw, measures, alerts = _monitor()
    gw.meal_codes = [503, 503, 503]
    monitor.check_forecast()
    assert alerts == []                      # a single failure is not enough
    monitor.check_forecast()
    monitor.check_forecast()
    assert alerts == ["forecast_failing"]    # alert sent only once
    assert monitor.check_forecast().ok
    assert [m.ok for m in measures] == [False, False, False, True]


def test_model_quality_alert_read_from_repository():
    report = {"status": "alert", "run_at": "2026-12-14T00:00:00Z", "champion_version": "1.0.0",
              "reasons": ["band accuracy below the manifest"]}
    monitor, _, measures, alerts = _monitor(report)
    measure = monitor.check_model_report()
    assert measure.kind == "model" and measure.ok is False and measure.detail == "alert"
    monitor.check_model_report()             # same report: no new alert
    assert alerts == ["model_quality"]


def test_synthetic_samples_are_stable_and_aligned():
    from datetime import datetime, timezone

    slots = sm.sample_slots(datetime(2026, 12, 14, 10, 7, 30, tzinfo=timezone.utc))
    assert slots[-1].minute == 5 and slots[0].minute == 5 and slots[0].hour == 9
    assert sm.synthetic_glucose(slots[0]) == sm.synthetic_glucose(slots[0])
    assert all(3.9 <= sm.synthetic_glucose(s) <= 10.0 for s in slots)

