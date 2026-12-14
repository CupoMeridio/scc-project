"""
FILE: saas_app/sla_monitor.py
RUOLO: SLA monitor (Deployment, una replica): agente di polling sul percorso della previsione.

- ogni 30 secondi il paziente di test dichiara un pasto (senza carboidrati) attraverso il gateway: il percorso
  completo (gateway, IAM, servizio paziente, servizio di previsione, PostgreSQL), quello a
  cui si riferisce l'obiettivo sul tempo di risposta;
- ogni 5 minuti il suo dispositivo simulato invia, sempre dal gateway, i campioni dell'ultima
  ora (i già presenti vengono ignorati), così il paziente ha sempre letture recenti;
- ogni 10 minuti legge dal Model Repository lo stato dell'ultimo controllo di qualità del
  Champion.
Ogni controllo è una riga di sla_measures (ruolo saas_sla: solo inserimento). Quando un valore
si avvicina al limite il monitor avvisa gli amministratori: riga [ALERT] nel log e, se
configurato, il webhook del canale di notifica (ALERT_WEBHOOK_URL).
"""

import logging
import math
import os
import signal
import ssl
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Callable, Deque, Dict, List, Optional

import httpx
from sqlalchemy import insert
from sqlalchemy.orm import Session

from saas_app.config import configure_logging, saas_settings
from saas_app.db import SessionLocal
from saas_app.models import SlaMeasure, utc_now

logger = logging.getLogger("sla-monitor")

FORECAST_INTERVAL_S = int(os.getenv("SLA_FORECAST_INTERVAL_SECONDS", "30"))
INGEST_INTERVAL_S = int(os.getenv("SLA_INGEST_INTERVAL_SECONDS", "300"))
MODEL_REPORT_INTERVAL_S = int(os.getenv("SLA_MODEL_REPORT_INTERVAL_SECONDS", "600"))

# Obiettivo: p99 <= 1 s. Si avvisa all'80% del limite, sugli ultimi 20 controlli (10 minuti).
LATENCY_LIMIT_MS = 1000.0
LATENCY_WARN_RATIO = 0.8
LATENCY_WINDOW = 20
# Due controlli falliti di fila (un minuto) bastano per avvisare: un guasto medio dura 3 minuti.
CONSECUTIVE_FAILURES_ALERT = 2
# Misure tenute in memoria se PostgreSQL non risponde (circa un'ora di controlli).
MAX_PENDING_MEASURES = 150
STEP_MINUTES = 5
HISTORY_SAMPLES = 13
# Pasto senza carboidrati: percorre tutto il percorso della previsione (modello compreso) ma
# non lascia code di assorbimento. Con pasti veri ogni 30 s la somma delle code delle ultime
# 6 ore supererebbe il tasso fisiologico massimo e il modello rifiuterebbe l'input.
SLA_MEAL = {"carbs_g": 0.0}


def synthetic_glucose(at: datetime) -> float:
    """Glicemia del paziente di test: oscillazione lenta e stabile, stessa per lo stesso istante."""
    minutes = at.timestamp() / 60.0
    return round(6.5 + 1.2 * math.sin(minutes / 180.0 * math.pi), 2)


def sample_slots(now: datetime) -> List[datetime]:
    """Gli istanti dell'ultima ora a passo di 5 minuti, come un sensore CGM reale."""
    last = now.replace(minute=(now.minute // STEP_MINUTES) * STEP_MINUTES, second=0, microsecond=0)
    return [last - timedelta(minutes=STEP_MINUTES * k) for k in range(HISTORY_SAMPLES - 1, -1, -1)]


class AlertState:
    """Un avviso parte quando una condizione diventa vera e una nota quando torna normale."""

    def __init__(self, notify: Callable[[str, str], None]):
        self._notify = notify
        self._active: Dict[str, bool] = {}

    def update(self, key: str, active: bool, message: str) -> None:
        if active and not self._active.get(key):
            self._notify(key, message)
        elif not active and self._active.get(key):
            logger.info("[RIENTRATO] %s", key)
        self._active[key] = active


class SlaMonitor:
    def __init__(self, gateway: httpx.Client, model_repo: httpx.Client, record: Callable[[SlaMeasure], None],
                 notify: Callable[[str, str], None], username: str, password: str, device_key: str,
                 patient_code: str, sni_hostname: Optional[str] = None):
        self.gateway = gateway
        self.model_repo = model_repo
        self.record = record
        self.alerts = AlertState(notify)
        self.username = username
        self.password = password
        self.device_key = device_key
        self.patient_code = patient_code
        self._extensions = {"sni_hostname": sni_hostname} if sni_hostname else {}
        self._latencies: Deque[float] = deque(maxlen=LATENCY_WINDOW)
        self._failures = {"forecast": 0, "ingest": 0}
        self._last_report_run: Optional[str] = None

    # --- percorso della previsione -------------------------------------------------------
    def _post(self, path: str, **kwargs) -> httpx.Response:
        return self.gateway.post(path, extensions=self._extensions, **kwargs)

    def _login(self) -> bool:
        resp = self._post("/api/auth/login", json={"username": self.username, "password": self.password})
        if resp.status_code != 200:
            logger.error("Login del paziente di test fallito (HTTP %s).", resp.status_code)
            return False
        return True

    def _declare_meal(self) -> httpx.Response:
        resp = self._post("/api/patient/meals", json=SLA_MEAL)
        if resp.status_code == 401:
            # Token di accesso scaduto: rinnovo con il refresh token, altrimenti nuovo login.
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
            # Senza letture recenti il servizio risponde ma il modello non viene chiamato.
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
                           f"previsione fallita {self._failures['forecast']} volte di fila (ultimo esito: {detail})")
        if ok:
            self._latencies.append(latency_ms)
            if len(self._latencies) == LATENCY_WINDOW:
                p99 = sorted(self._latencies)[-1]  # su 20 campioni il p99 coincide con il massimo
                self.alerts.update("latency_high", p99 > LATENCY_LIMIT_MS * LATENCY_WARN_RATIO,
                                   f"p99 della previsione {p99:.0f} ms negli ultimi {LATENCY_WINDOW} controlli "
                                   f"(limite {LATENCY_LIMIT_MS:.0f} ms)")
        return measure

    # --- ingestione del dispositivo simulato ----------------------------------------------
    def check_ingest(self) -> SlaMeasure:
        started = time.perf_counter()
        codes: List[int] = []
        detail = ""
        try:
            for slot in sample_slots(utc_now()):
                resp = self._post("/api/cgm/ingest", headers={"X-Device-Key": self.device_key}, json={
                    "patient_code": self.patient_code,
                    "glucose_mmol": synthetic_glucose(slot),
                    "insulin_u": 0.0,
                    "insulin_next_u": [0.0] * 6,
                    "cho_rate": 0.0,
                    "recorded_at": slot.isoformat(),
                })
                codes.append(resp.status_code)
                if resp.status_code not in (200, 201, 202):
                    detail = resp.text[:120]
                    break
            ok = bool(codes) and all(c in (200, 201, 202) for c in codes)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"[:200]
        measure = SlaMeasure(measured_at=utc_now(), kind="ingest", ok=ok, status_code=codes[-1] if codes else None,
                             latency_ms=round((time.perf_counter() - started) * 1000.0, 1),
                             detail=(detail or f"{len(codes)} campioni")[:200])
        self.record(measure)
        self._failures["ingest"] = 0 if ok else self._failures["ingest"] + 1
        self.alerts.update("ingest_failing", self._failures["ingest"] >= CONSECUTIVE_FAILURES_ALERT,
                           f"invio dei campioni fallito {self._failures['ingest']} volte di fila ({detail})")
        return measure

    # --- qualità del Champion ---------------------------------------------------------------
    def check_model_report(self) -> Optional[SlaMeasure]:
        try:
            resp = self.model_repo.get("/reports/latest")
        except Exception as exc:
            logger.error("Model Repository non raggiungibile: %s", exc)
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
                               f"controllo di qualità del Champion {report.get('champion_version')}: "
                               + "; ".join(report.get("reasons") or []))
        return measure


_MEASURE_COLUMNS = ("measured_at", "kind", "ok", "status_code", "latency_ms", "detail")


class MeasureStore:
    """Scrive le misure in PostgreSQL; se non risponde le tiene in memoria e riprova."""

    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory
        self._pending: Deque[SlaMeasure] = deque(maxlen=MAX_PENDING_MEASURES)

    def __call__(self, measure: SlaMeasure) -> None:
        self._pending.append(measure)
        try:
            # INSERT semplice, senza RETURNING: il ruolo saas_sla non può leggere la tabella.
            rows = [{c: getattr(m, c) for c in _MEASURE_COLUMNS} for m in self._pending]
            with self._session_factory() as db:
                db.execute(insert(SlaMeasure.__table__), rows)
                db.commit()
            self._pending.clear()
        except Exception as exc:
            logger.error("Misura non salvata (in coda: %d): %s", len(self._pending), exc)


def make_notifier(webhook_url: str) -> Callable[[str, str], None]:
    def notify(key: str, message: str) -> None:
        logger.warning("[ALERT] %s: %s", key, message)
        if not webhook_url:
            return
        try:
            httpx.post(webhook_url, json={"source": "sla-monitor", "alert": key, "message": message,
                                          "at": utc_now().isoformat()}, timeout=5.0)
        except Exception as exc:
            logger.error("Notifica agli amministratori non inviata: %s", exc)
    return notify


_running = True


def _stop(_signum, _frame) -> None:
    global _running
    _running = False


def main() -> int:
    configure_logging()
    saas_settings.validate_security_secrets(require_jwt=False)
    password = os.getenv("SLA_PATIENT_PASSWORD", "")
    device_key = os.getenv("SLA_DEVICE_KEY", "")
    if not password or not device_key:
        logger.error("[FAIL-CLOSED] SLA_PATIENT_PASSWORD o SLA_DEVICE_KEY mancanti.")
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
        username=os.getenv("SLA_PATIENT_USERNAME", "sla-monitor"), password=password, device_key=device_key,
        patient_code=os.getenv("SLA_PATIENT_CODE", "SLA-MONITOR"), sni_hostname=sni,
    )
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    monitor._login()
    monitor.check_ingest()
    next_run = {"forecast": time.monotonic() + 15, "ingest": time.monotonic() + INGEST_INTERVAL_S,
                "model": time.monotonic()}
    logger.info("[✓] SLA monitor avviato (previsione ogni %ds, campioni ogni %ds).", FORECAST_INTERVAL_S,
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
