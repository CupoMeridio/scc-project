"""
FILE: saas_app/sla_monitor.py
PURPOSE: SLA monitor (Deployment, one replica): polling agent on the forecast path.

- every 30 seconds the test patient declares a meal (without carbohydrates) through the gateway: the complete
  path (gateway, IAM, patient service, prediction service, PostgreSQL), the one the
  response time objective refers to;
- every 5 minutes its simulated device sends, again through the gateway and with its device token,
  one transmission with the samples of the last hour (those already present are ignored), so the
  patient always has recent readings. Like a real device it renews the token before the expiry;
- every 10 minutes it reads from the Model Repository the status of the latest quality check of the
  Champion.
Each check is a row of sla_measures (role saas_sla: insert only). When a value
gets close to the limit the monitor notifies the administrators: an [ALERT] line in the log and, if
configured, the webhook of the notification channel (ALERT_WEBHOOK_URL).
"""

import logging
import math
import os
import signal
import ssl
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, Dict, List, Optional

import httpx
from sqlalchemy import insert
from sqlalchemy.orm import Session

from common.token_times import token_times
from saas_app.config import configure_logging, saas_settings
from saas_app.db import SessionLocal
from saas_app.models import SlaMeasure, utc_now

logger = logging.getLogger("sla-monitor")

FORECAST_INTERVAL_S = int(os.getenv("SLA_FORECAST_INTERVAL_SECONDS", "30"))
INGEST_INTERVAL_S = int(os.getenv("SLA_INGEST_INTERVAL_SECONDS", "300"))
MODEL_REPORT_INTERVAL_S = int(os.getenv("SLA_MODEL_REPORT_INTERVAL_SECONDS", "600"))

# Objective: p99 <= 1 s. The alert fires at 80% of the limit, over the last 20 checks (10 minutes).
LATENCY_LIMIT_MS = 1000.0
LATENCY_WARN_RATIO = 0.8
LATENCY_WINDOW = 20
# Two failed checks in a row (one minute) are enough to alert: an average fault lasts 3 minutes.
CONSECUTIVE_FAILURES_ALERT = 2
# Measures kept in memory if PostgreSQL does not answer (about one hour of checks).
MAX_PENDING_MEASURES = 150
STEP_MINUTES = 5
HISTORY_SAMPLES = 13
# Meal without carbohydrates: it travels the whole forecast path (model included) but
# leaves no absorption tails. With real meals every 30 s the sum of the tails of the last
# 6 hours would exceed the maximum physiological rate and the model would reject the input.
SLA_MEAL = {"carbs_g": 0.0}


def synthetic_glucose(at: datetime) -> float:
    """Glucose of the test patient: slow, stable oscillation, the same for the same instant."""
    minutes = at.timestamp() / 60.0
    return round(6.5 + 1.2 * math.sin(minutes / 180.0 * math.pi), 2)


def sample_slots(now: datetime) -> List[datetime]:
    """The instants of the last hour at a 5-minute step, like a real CGM sensor."""
    last = now.replace(minute=(now.minute // STEP_MINUTES) * STEP_MINUTES, second=0, microsecond=0)
    return [last - timedelta(minutes=STEP_MINUTES * k) for k in range(HISTORY_SAMPLES - 1, -1, -1)]


class AlertState:
    """An alert goes out when a condition becomes true, and a note when it returns to normal."""

    def __init__(self, notify: Callable[[str, str], None]):
        self._notify = notify
        self._active: Dict[str, bool] = {}

    def update(self, key: str, active: bool, message: str) -> None:
        if active and not self._active.get(key):
            self._notify(key, message)
        elif not active and self._active.get(key):
            logger.info("[RIENTRATO] %s", key)
        self._active[key] = active


class DeviceToken:
    """Token of the simulated device, renewed through the gateway after half of its validity.

    The first token is issued by the IAM at deploy time and read from a mounted Secret, which the
    kubelet keeps up to date: after a restart the monitor starts again from that file.
    """

    def __init__(self, post: Callable[..., httpx.Response], token_file: str = "", initial: str = ""):
        self._post = post
        self._token_file = token_file
        self.token = initial or self._read_file()

    def _read_file(self) -> str:
        if not self._token_file:
            return ""
        try:
            with open(self._token_file, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError as exc:
            logger.error("Device token file unreadable: %s", exc)
            return ""

    def current(self) -> str:
        now = datetime.now(timezone.utc).timestamp()
        iat, exp = token_times(self.token)
        if exp <= now:
            # Expired in memory: the Secret may hold a newer token issued by a deploy.
            self.token = self._read_file()
            iat, exp = token_times(self.token)
        if self.token and now >= iat + (exp - iat) / 2:
            resp = self._post("/api/auth/device/renew", headers={"Authorization": f"Bearer {self.token}"})
            if resp.status_code == 200:
                self.token = str(resp.json()["device_token"])
            else:
                logger.error("Device token renewal refused (HTTP %s).", resp.status_code)
        return self.token


class SlaMonitor:
    def __init__(self, gateway: httpx.Client, model_repo: httpx.Client, record: Callable[[SlaMeasure], None],
                 notify: Callable[[str, str], None], username: str, password: str,
                 device_token_file: str = "", device_token: str = "", sni_hostname: Optional[str] = None):
        self.gateway = gateway
        self.model_repo = model_repo
        self.record = record
        self.alerts = AlertState(notify)
        self.username = username
        self.password = password
        self._extensions = {"sni_hostname": sni_hostname} if sni_hostname else {}
        self.device_token = DeviceToken(self._post, token_file=device_token_file, initial=device_token)
        self._latencies: Deque[float] = deque(maxlen=LATENCY_WINDOW)
        self._failures = {"forecast": 0, "ingest": 0}
        self._last_report_run: Optional[str] = None

    # --- forecast path ----------------------------------------------------------------
    def _post(self, path: str, **kwargs) -> httpx.Response:
        return self.gateway.post(path, extensions=self._extensions, **kwargs)

    def _login(self) -> bool:
        resp = self._post("/api/auth/login", json={"username": self.username, "password": self.password})
        if resp.status_code != 200:
            logger.error("Test patient login failed (HTTP %s).", resp.status_code)
            return False
        return True

    def _declare_meal(self) -> httpx.Response:
        resp = self._post("/api/patient/meals", json=SLA_MEAL)
        if resp.status_code == 401:
            # Access token expired: renewal with the refresh token, otherwise a new login.
            refreshed = self._post("/api/auth/refresh")
            if refreshed.status_code != 200 and not self._login():
                return resp
            resp = self._post("/api/patient/meals", json=SLA_MEAL)
        return resp

    def check_forecast(self) -> SlaMeasure:
        started = time.perf_counter()
        status_code: Optional[int] = None
        detail = ""
        try:
            resp = self._declare_meal()
            status_code = resp.status_code
            outcome = resp.json().get("outcome_code") if resp.status_code == 200 else None
            # Without recent readings the service answers but the model is not called.
            ok = resp.status_code == 200 and outcome not in (None, "NO_RECENT_DATA")
            detail = str(outcome or resp.text[:120])
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"[:200]
        latency_ms = (time.perf_counter() - started) * 1000.0
        measure = SlaMeasure(measured_at=utc_now(), kind="forecast", ok=ok, status_code=status_code,
                             latency_ms=round(latency_ms, 1), detail=detail[:200])
        self.record(measure)
        self._failures["forecast"] = 0 if ok else self._failures["forecast"] + 1
        self.alerts.update("forecast_failing", self._failures["forecast"] >= CONSECUTIVE_FAILURES_ALERT,
                           f"forecast failed {self._failures['forecast']} times in a row (last outcome: {detail})")
        if ok:
            self._latencies.append(latency_ms)
            if len(self._latencies) == LATENCY_WINDOW:
                p99 = sorted(self._latencies)[-1]  # over 20 samples the p99 is the maximum
                self.alerts.update("latency_high", p99 > LATENCY_LIMIT_MS * LATENCY_WARN_RATIO,
                                   f"forecast p99 {p99:.0f} ms over the last {LATENCY_WINDOW} checks "
                                   f"(limit {LATENCY_LIMIT_MS:.0f} ms)")
        return measure

    # --- simulated device ingestion ---------------------------------------------------
    def check_ingest(self) -> SlaMeasure:
        started = time.perf_counter()
        status_code: Optional[int] = None
        detail = ""
        samples = sample_slots(utc_now())
        try:
            resp = self._post("/api/cgm/ingest", headers={"Authorization": f"Bearer {self.device_token.current()}"},
                              json={"samples": [{
                                  "glucose_mmol": synthetic_glucose(slot),
                                  "insulin_u": 0.0,
                                  "insulin_next_u": [0.0] * 6,
                                  "cho_rate": 0.0,
                                  "recorded_at": slot.isoformat(),
                              } for slot in samples]})
            status_code = resp.status_code
            ok = resp.status_code in (200, 201, 202)
            if not ok:
                detail = resp.text[:120]
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"[:200]
        measure = SlaMeasure(measured_at=utc_now(), kind="ingest", ok=ok, status_code=status_code,
                             latency_ms=round((time.perf_counter() - started) * 1000.0, 1),
                             detail=(detail or f"{len(samples)} samples")[:200])
        self.record(measure)
        self._failures["ingest"] = 0 if ok else self._failures["ingest"] + 1
        self.alerts.update("ingest_failing", self._failures["ingest"] >= CONSECUTIVE_FAILURES_ALERT,
                           f"sending the samples failed {self._failures['ingest']} times in a row ({detail})")
        return measure

    # --- Champion quality ---------------------------------------------------------------
    def check_model_report(self) -> Optional[SlaMeasure]:
        try:
            resp = self.model_repo.get("/reports/latest")
        except Exception as exc:
            logger.error("Model Repository unreachable: %s", exc)
            return None
        if resp.status_code == 404:
            return None
        report = resp.json()
        status = str(report.get("status", "unknown"))
        measure = SlaMeasure(measured_at=utc_now(), kind="model", ok=status != "alert", status_code=resp.status_code,
                             detail=status)
        self.record(measure)
        run_at = str(report.get("run_at"))
        if run_at != self._last_report_run:
            self._last_report_run = run_at
            self.alerts.update("model_quality", status == "alert",
                               f"quality check of Champion {report.get('champion_version')}: "
                               + "; ".join(report.get("reasons") or []))
        return measure


_MEASURE_COLUMNS = ("measured_at", "kind", "ok", "status_code", "latency_ms", "detail")


class MeasureStore:
    """Write the measures to PostgreSQL; if it does not answer, keep them in memory and retry."""

    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory
        self._pending: Deque[SlaMeasure] = deque(maxlen=MAX_PENDING_MEASURES)

    def __call__(self, measure: SlaMeasure) -> None:
        self._pending.append(measure)
        try:
            # Plain INSERT, without RETURNING: the saas_sla role cannot read the table.
            rows = [{c: getattr(m, c) for c in _MEASURE_COLUMNS} for m in self._pending]
            with self._session_factory() as db:
                db.execute(insert(SlaMeasure.__table__), rows)
                db.commit()
            self._pending.clear()
        except Exception as exc:
            logger.error("Measure not saved (queued: %d): %s", len(self._pending), exc)


def make_notifier(webhook_url: str) -> Callable[[str, str], None]:
    def notify(key: str, message: str) -> None:
        logger.warning("[ALERT] %s: %s", key, message)
        if not webhook_url:
            return
        try:
            httpx.post(webhook_url, json={"source": "sla-monitor", "alert": key, "message": message,
                                          "at": utc_now().isoformat()}, timeout=5.0)
        except Exception as exc:
            logger.error("Notification to the administrators not sent: %s", exc)
    return notify


_running = True


def _stop(_signum, _frame) -> None:
    global _running
    _running = False


def main() -> int:
    configure_logging()
    saas_settings.validate_security_secrets(require_jwt=False)
    password = os.getenv("SLA_PATIENT_PASSWORD", "")
    token_file = os.getenv("SLA_DEVICE_TOKEN_FILE", "/etc/sla-device/token")
    if not password:
        logger.error("[FAIL-CLOSED] SLA_PATIENT_PASSWORD missing.")
        return 1
    gateway_ca = os.getenv("GATEWAY_CA_CERT_PATH", "")
    gateway_verify = ssl.create_default_context(cafile=gateway_ca) if gateway_ca else True
    repo_ca = os.getenv("MODEL_CA_CERT_PATH", "")
    sni = os.getenv("GATEWAY_HOST", "localhost")
    gateway = httpx.Client(base_url=os.getenv("GATEWAY_URL", "https://nginx-ingress-controller.nginx-ingress.svc"),
                           headers={"Host": sni}, verify=gateway_verify, timeout=10.0)
    model_repo = httpx.Client(base_url=os.getenv("MODEL_REPO_URL", "https://diabetes-model-repo"),
                              verify=ssl.create_default_context(cafile=repo_ca) if repo_ca else True, timeout=10.0)
    monitor = SlaMonitor(
        gateway, model_repo, MeasureStore(SessionLocal),
        make_notifier(os.getenv("ALERT_WEBHOOK_URL", "")),
        username=os.getenv("SLA_PATIENT_USERNAME", "sla-monitor"), password=password,
        device_token_file=token_file, sni_hostname=sni,
    )
    if not monitor.device_token.token:
        logger.error("Device token missing in %s: the ingestion checks will fail.", token_file)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    monitor._login()
    monitor.check_ingest()
    next_run = {"forecast": time.monotonic() + 15, "ingest": time.monotonic() + INGEST_INTERVAL_S,
                "model": time.monotonic()}
    logger.info("[✓] SLA monitor started (forecast every %ds, samples every %ds).", FORECAST_INTERVAL_S,
                INGEST_INTERVAL_S)
    while _running:
        now = time.monotonic()
        if now >= next_run["forecast"]:
            next_run["forecast"] = now + FORECAST_INTERVAL_S
            monitor.check_forecast()
        if now >= next_run["ingest"]:
            next_run["ingest"] = now + INGEST_INTERVAL_S
            monitor.check_ingest()
        if now >= next_run["model"]:
            next_run["model"] = now + MODEL_REPORT_INTERVAL_S
            monitor.check_model_report()
        try:
            with open("/tmp/sla-monitor-alive", "w", encoding="utf-8") as fh:  # nosec B108 - probe
                fh.write(utc_now().isoformat())
        except OSError:
            pass
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
