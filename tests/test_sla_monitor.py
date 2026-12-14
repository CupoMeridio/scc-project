"""SLA monitor: misure, rinnovo della sessione e avvisi, con gateway e repository simulati."""

import json

import httpx

from saas_app import sla_monitor as sm


class Gateway:
    """Gateway finto: login, refresh, pasti e campioni, con risposte programmabili."""

    def __init__(self):
        self.meal_codes = []          # codici da restituire ai prossimi pasti (poi 200)
        self.ingested = []
        self.meals = []
        self.logins = 0
        self.refreshes = 0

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
            return httpx.Response(code, json={"detail": "errore"})
        if path == "/api/cgm/ingest":
            assert request.headers["X-Device-Key"] == "device-key"
            self.ingested.append(json.loads(request.content))
            return httpx.Response(202, json={"status": "queued"})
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
        username="sla-monitor", password="pw", device_key="device-key", patient_code="SLA-MONITOR",
    )
    return monitor, gw, measures, alerts


def test_forecast_and_ingest_measures_and_session_renewal():
    monitor, gw, measures, alerts = _monitor()
    ok = monitor.check_forecast()
    assert ok.kind == "forecast" and ok.ok and ok.latency_ms is not None
    # Nessun carboidrato: i pasti di test non accumulano assorbimento nell'input del modello.
    assert gw.meals == [{"carbs_g": 0.0}]

    # Token di accesso scaduto: il monitor rinnova la sessione e ripete la richiesta.
    gw.meal_codes = [401]
    assert monitor.check_forecast().ok and gw.refreshes == 1

    ingest = monitor.check_ingest()
    assert ingest.ok and len(gw.ingested) == sm.HISTORY_SAMPLES
    times = [s["recorded_at"] for s in gw.ingested]
    assert times == sorted(times) and len(set(times)) == sm.HISTORY_SAMPLES
    assert alerts == []


def test_alert_after_consecutive_failures_then_recovery():
    monitor, gw, measures, alerts = _monitor()
    gw.meal_codes = [503, 503, 503]
    monitor.check_forecast()
    assert alerts == []                      # un solo fallimento non basta
    monitor.check_forecast()
    monitor.check_forecast()
    assert alerts == ["forecast_failing"]    # avviso una volta sola
    assert monitor.check_forecast().ok
    assert [m.ok for m in measures] == [False, False, False, True]


def test_model_quality_alert_read_from_repository():
    report = {"status": "alert", "run_at": "2026-12-14T00:00:00Z", "champion_version": "1.0.0",
              "reasons": ["accuratezza delle fasce sotto il manifest"]}
    monitor, _, measures, alerts = _monitor(report)
    measure = monitor.check_model_report()
    assert measure.kind == "model" and measure.ok is False and measure.detail == "alert"
    monitor.check_model_report()             # stesso report: nessun nuovo avviso
    assert alerts == ["model_quality"]


def test_synthetic_samples_are_stable_and_aligned():
    from datetime import datetime, timezone

    slots = sm.sample_slots(datetime(2026, 12, 14, 10, 7, 30, tzinfo=timezone.utc))
    assert slots[-1].minute == 5 and slots[0].minute == 5 and slots[0].hour == 9
    assert sm.synthetic_glucose(slots[0]) == sm.synthetic_glucose(slots[0])
    assert all(3.9 <= sm.synthetic_glucose(s) <= 10.0 for s in slots)

