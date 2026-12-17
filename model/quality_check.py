"""
FILE: model/quality_check.py
PURPOSE: In-service quality of the Champion, checked at every weekly run of the trainer.

On the last week of forecasts made by the version in service (pseudonymised view
v_training_forecasts, with the glucose measured 30 minutes later) it computes RMSE and band
accuracy and compares them with the values written in the manifest at evaluation time. If RMSE
worsens by more than 20% or the accuracy loses more than 5 points, the report is an "alert":
the SLA monitor reads it from the Model Repository and notifies the administrators.
"""

import datetime
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List

from common import classify_glucose

QUALITY_WINDOW_DAYS = 7
MAX_RMSE_INCREASE = 0.20        # +20% over the manifest
MAX_ACCURACY_DROP = 0.05        # -5 percentage points
# Below this number of verified forecasts the comparison is not meaningful.
MIN_FORECASTS = 30


@dataclass(frozen=True)
class ForecastOutcome:
    model_version: str
    forecasted_mmol: float
    actual_mmol: float


def psycopg_dsn(database_url: str) -> str:
    """The SQLAlchemy URL of the Secrets (postgresql+psycopg://) in the form psycopg accepts."""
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
    """Check report: status ok, alert or insufficient_data, with the compared values."""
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
            f"RMSE {rmse:.3f} mmol/L above +{MAX_RMSE_INCREASE:.0%} of the manifest ({float(ref_rmse):.3f})"
        )
    if acc < float(ref_acc) - MAX_ACCURACY_DROP:
        report["reasons"].append(
            f"band accuracy {acc:.1%} more than {MAX_ACCURACY_DROP * 100:.0f} points below the manifest ({float(ref_acc):.1%})"
        )
    report["status"] = "alert" if report["reasons"] else "ok"
    return report
