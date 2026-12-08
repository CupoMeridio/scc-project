"""
FILE: saas_app/trends.py
RUOLO: Confronto previsto/misurato (RF11) e rilevamento dei trend del paziente (RF12).

Funzioni pure sui pasti del periodo: nessun accesso al DB, quindi testabili da sole.
Le soglie sono costanti con nome, così il medico (e la relazione) sanno cosa significa
"deviazione significativa", "frequente" o "ricorrente".
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Sequence

from common import classify_glucose

# RF11: una deviazione è significativa se supera 1.5 mmol/L (27 mg/dL, circa 1.5 volte
# l'RMSE del modello sul test set) oppure se previsto e misurato cadono in zone cliniche
# diverse (ipoglicemia, nel target, iperglicemia), con la stessa regola degli esiti RF06/RF07.
DEVIATION_SIGNIFICANT_MMOL = 1.5
# RF12: un pasto è "sotto la dieta" se usa meno della metà del limite prescritto.
BELOW_DIET_FRACTION = 0.5
# RF12: un comportamento è "frequente" se riguarda almeno il 30% dei pasti del periodo.
FREQUENT_PCT = 30.0
# RF12: un errore del modello è "ricorrente" se si ripete almeno 3 volte nella stessa
# direzione e copre almeno il 30% delle previsioni verificabili.
RECURRING_MIN_COUNT = 3
# RF12: un episodio di rischio è "isolato" se non ce ne sono altri entro 24 ore.
EPISODE_WINDOW_HOURS = 24

FORECAST_HORIZON = timedelta(minutes=30)


@dataclass
class Deviation:
    meal_id: int
    declared_at: datetime
    target_at: datetime
    forecasted_glucose_mmol: float
    actual_glucose_30m_mmol: float
    deviation_mmol: float
    significant: bool


@dataclass
class Trend:
    code: str
    label: str
    severity: str  # "info" | "warning"


@dataclass
class TrendAnalysis:
    deviations: List[Deviation] = field(default_factory=list)
    below_diet_meals_pct: float = 0.0
    above_diet_meals_pct: float = 0.0
    significant_deviations_count: int = 0
    overestimation_count: int = 0
    underestimation_count: int = 0
    isolated_episodes_count: int = 0
    clustered_episodes_count: int = 0
    detected: List[Trend] = field(default_factory=list)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _risk_zone(glucose_mmol: float, target_min_mmol: float, target_max_mmol: float) -> str:
    """Zona clinica con la stessa regola di `map_prediction_to_outcome` (RF06/RF07)."""
    cls = classify_glucose(glucose_mmol)
    if cls in (1, 2) or glucose_mmol < target_min_mmol:
        return "hypo"
    if cls in (6, 7) or glucose_mmol >= target_max_mmol:
        return "hyper"
    return "target"


def compute_deviations(
    meals: Sequence, target_min_mmol: float = 3.9, target_max_mmol: float = 10.0
) -> List[Deviation]:
    """RF11: previsto meno misurato a +30 min, per ogni pasto con entrambi i valori."""
    out: List[Deviation] = []
    for m in meals:
        if (
            m.outcome_code == "NO_RECENT_DATA"
            or m.forecasted_glucose_mmol is None
            or m.actual_glucose_30m_mmol is None
        ):
            continue
        dev = m.forecasted_glucose_mmol - m.actual_glucose_30m_mmol
        significant = abs(dev) >= DEVIATION_SIGNIFICANT_MMOL or (
            _risk_zone(m.forecasted_glucose_mmol, target_min_mmol, target_max_mmol)
            != _risk_zone(m.actual_glucose_30m_mmol, target_min_mmol, target_max_mmol)
        )
        declared = _utc(m.declared_at)
        out.append(
            Deviation(
                meal_id=m.id,
                declared_at=declared,
                target_at=declared + FORECAST_HORIZON,
                forecasted_glucose_mmol=m.forecasted_glucose_mmol,
                actual_glucose_30m_mmol=m.actual_glucose_30m_mmol,
                deviation_mmol=round(dev, 2),
                significant=significant,
            )
        )
    out.sort(key=lambda d: d.declared_at)
    return out


def _split_episodes(flag_times: List[datetime]) -> tuple[int, int]:
    """Conta gli episodi di rischio isolati e quelli con un altro episodio entro 24 ore."""
    window = timedelta(hours=EPISODE_WINDOW_HOURS)
    times = sorted(flag_times)
    isolated = 0
    for i, t in enumerate(times):
        near_prev = i > 0 and t - times[i - 1] <= window
        near_next = i + 1 < len(times) and times[i + 1] - t <= window
        if not (near_prev or near_next):
            isolated += 1
    return isolated, len(times) - isolated


def analyze_trends(
    meals: Sequence,
    diet_limit_g: float,
    target_min_mmol: float = 3.9,
    target_max_mmol: float = 10.0,
) -> TrendAnalysis:
    """RF11 e RF12 sui pasti del periodo selezionato."""
    res = TrendAnalysis()
    res.deviations = compute_deviations(meals, target_min_mmol, target_max_mmol)
    res.significant_deviations_count = sum(1 for d in res.deviations if d.significant)
    res.overestimation_count = sum(1 for d in res.deviations if d.deviation_mmol >= DEVIATION_SIGNIFICANT_MMOL)
    res.underestimation_count = sum(1 for d in res.deviations if d.deviation_mmol <= -DEVIATION_SIGNIFICANT_MMOL)

    n = len(meals)
    if n:
        res.above_diet_meals_pct = round(sum(1 for m in meals if m.carbs_g > diet_limit_g) / n * 100.0, 1)
        res.below_diet_meals_pct = round(
            sum(1 for m in meals if m.carbs_g < diet_limit_g * BELOW_DIET_FRACTION) / n * 100.0, 1
        )

    res.isolated_episodes_count, res.clustered_episodes_count = _split_episodes(
        [_utc(m.declared_at) for m in meals if m.doctor_flag]
    )

    detected: List[Trend] = []
    if res.above_diet_meals_pct >= FREQUENT_PCT:
        detected.append(Trend(
            "FREQUENT_ABOVE_DIET",
            f"Carboidrati sopra la dieta nel {res.above_diet_meals_pct:.0f}% dei pasti",
            "warning",
        ))
    if res.below_diet_meals_pct >= FREQUENT_PCT:
        detected.append(Trend(
            "FREQUENT_BELOW_DIET",
            f"Carboidrati sotto metà della dieta nel {res.below_diet_meals_pct:.0f}% dei pasti",
            "warning",
        ))
    evaluated = len(res.deviations)
    for count, code, label in (
        (res.overestimation_count, "RECURRING_OVERESTIMATION", "sovrastima"),
        (res.underestimation_count, "RECURRING_UNDERESTIMATION", "sottostima"),
    ):
        if count >= RECURRING_MIN_COUNT and count / evaluated * 100.0 >= FREQUENT_PCT:
            detected.append(Trend(
                code,
                f"Errore ricorrente del modello: {label} di almeno {DEVIATION_SIGNIFICANT_MMOL} mmol/L "
                f"in {count} previsioni su {evaluated}",
                "warning",
            ))
    if res.clustered_episodes_count:
        detected.append(Trend(
            "CLUSTERED_EPISODES",
            f"{res.clustered_episodes_count} episodi di rischio ravvicinati (entro {EPISODE_WINDOW_HOURS} ore)",
            "warning",
        ))
    if res.isolated_episodes_count:
        detected.append(Trend(
            "ISOLATED_EPISODES",
            f"{res.isolated_episodes_count} episodi di rischio isolati",
            "info",
        ))
    if not detected:
        detected.append(Trend("NONE", "Nessun trend rilevante nel periodo", "info"))
    res.detected = detected
    return res

