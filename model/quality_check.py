"""
FILE: model/quality_check.py
RUOLO: Qualità in servizio del Champion, controllata a ogni giro settimanale del trainer.

Sulle previsioni dell'ultima settimana fatte dalla versione in servizio (vista pseudonimizzata
v_training_forecasts, con la glicemia misurata 30 minuti dopo) calcola RMSE e accuratezza
delle fasce e le confronta con i valori scritti nel manifest alla valutazione. Se l'RMSE
peggiora di oltre il 20% o l'accuratezza perde più di 5 punti, il report è un "alert":
l'SLA monitor lo legge dal Model Repository e avvisa gli amministratori.
"""

import datetime
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List

from common import classify_glucose

QUALITY_WINDOW_DAYS = 7
MAX_RMSE_INCREASE = 0.20        # +20% rispetto al manifest
MAX_ACCURACY_DROP = 0.05        # -5 punti percentuali
# Sotto questo numero di previsioni verificate il confronto non è significativo.
MIN_FORECASTS = 30


@dataclass(frozen=True)
class ForecastOutcome:
    model_version: str
    forecasted_mmol: float
    actual_mmol: float


def psycopg_dsn(database_url: str) -> str:
    """L'URL SQLAlchemy dei Secret (postgresql+psycopg://) nella forma accettata da psycopg."""
    return database_url.replace("postgresql+psycopg://", "postgresql://")


def fetch_recent_forecasts(database_url: str, since: datetime.datetime) -> List[ForecastOutcome]:
    import psycopg

    with psycopg.connect(psycopg_dsn(database_url)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT model_version, forecasted_glucose_mmol, actual_glucose_30m_mmol "
            "FROM v_training_forecasts WHERE declared_at >= %s",
            (since,),
        )
        return [ForecastOutcome(str(v), float(f), float(a)) for v, f, a in cur.fetchall()]


def check_champion_quality(
    forecasts: Iterable[ForecastOutcome],
    champion_meta: Dict[str, Any],
    now: datetime.datetime,
) -> Dict[str, Any]:
    """Report del controllo: status ok, alert o insufficient_data, con i valori confrontati."""
    version = str(champion_meta.get("model_version", "unknown"))
    reference = champion_meta.get("test_metrics") or {}
    ref_rmse = reference.get("test_rmse_mmol_l")
    ref_acc = reference.get("test_risk_class_accuracy")
    own = [f for f in forecasts if f.model_version == version]
    report: Dict[str, Any] = {
        "type": "champion_quality",
        "run_at": now.isoformat(),
        "champion_version": version,
        "window_days": QUALITY_WINDOW_DAYS,
        "n_forecasts": len(own),
        "manifest_rmse_mmol_l": ref_rmse,
        "manifest_band_accuracy": ref_acc,
        "rmse_mmol_l": None,
        "band_accuracy": None,
        "reasons": [],
    }
    if len(own) < MIN_FORECASTS or ref_rmse is None or ref_acc is None:
        report["status"] = "insufficient_data"
        return report

    rmse = math.sqrt(sum((f.forecasted_mmol - f.actual_mmol) ** 2 for f in own) / len(own))
    acc = sum(classify_glucose(f.forecasted_mmol) == classify_glucose(f.actual_mmol) for f in own) / len(own)
    report["rmse_mmol_l"] = round(rmse, 4)
    report["band_accuracy"] = round(acc, 4)
    if rmse > float(ref_rmse) * (1.0 + MAX_RMSE_INCREASE):
        report["reasons"].append(
            f"RMSE {rmse:.3f} mmol/L oltre il +{MAX_RMSE_INCREASE:.0%} del manifest ({float(ref_rmse):.3f})"
        )
    if acc < float(ref_acc) - MAX_ACCURACY_DROP:
        report["reasons"].append(
            f"accuratezza delle fasce {acc:.1%} oltre {MAX_ACCURACY_DROP * 100:.0f} punti sotto il manifest ({float(ref_acc):.1%})"
        )
    report["status"] = "alert" if report["reasons"] else "ok"
    return report
