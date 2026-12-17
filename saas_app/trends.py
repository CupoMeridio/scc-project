"""
FILE: saas_app/trends.py
PURPOSE: Forecast/measurement comparison (RF11) and patient trend detection (RF12).

Pure functions over the meals of the period: no DB access, so they can be tested on their own.
The thresholds are named constants, so the doctor (and the report) know what
"significant deviation", "frequent" or "recurring" mean.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Sequence

from common import classify_glucose

# RF11: a deviation is significant if it exceeds 1.5 mmol/L (27 mg/dL, about 1.5 times
# the model RMSE on the test set) or if forecast and measurement fall in different clinical zones
# (hypoglycemia, in target, hyperglycemia), with the same rule as the RF06/RF07 outcomes.
DEVIATION_SIGNIFICANT_MMOL = 1.5
# RF12: a meal is "below the diet" if it uses less than half of the prescribed limit.
BELOW_DIET_FRACTION = 0.5
# RF12: a behaviour is "frequent" if it concerns at least 30% of the meals of the period.
FREQUENT_PCT = 30.0
# RF12: a model error is "recurring" if it repeats at least 3 times in the same
# direction and covers at least 30% of the verifiable forecasts.
RECURRING_MIN_COUNT = 3
# RF12: a risk episode is "isolated" if there is no other one within 24 hours.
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
    """Clinical zone with the same rule as `map_prediction_to_outcome` (RF06/RF07)."""
    cls = classify_glucose(glucose_mmol)
    if cls in (1, 2) or glucose_mmol < target_min_mmol:
        return "hypo"
    if cls in (6, 7) or glucose_mmol >= target_max_mmol:
        return "hyper"
    return "target"


def compute_deviations(
    meals: Sequence, target_min_mmol: float = 3.9, target_max_mmol: float = 10.0
) -> List[Deviation]:
    """RF11: forecast minus measurement at +30 min, for each meal with both values."""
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
    """Count the isolated risk episodes and those with another episode within 24 hours."""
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
    """RF11 and RF12 on the meals of the selected period."""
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
            f"Carbohydrates above the diet in {res.above_diet_meals_pct:.0f}% of meals",
            "warning",
        ))
    if res.below_diet_meals_pct >= FREQUENT_PCT:
        detected.append(Trend(
            "FREQUENT_BELOW_DIET",
            f"Carbohydrates below half the diet in {res.below_diet_meals_pct:.0f}% of meals",
            "warning",
        ))
    evaluated = len(res.deviations)
    for count, code, label in (
        (res.overestimation_count, "RECURRING_OVERESTIMATION", "overestimation"),
        (res.underestimation_count, "RECURRING_UNDERESTIMATION", "underestimation"),
    ):
        if count >= RECURRING_MIN_COUNT and count / evaluated * 100.0 >= FREQUENT_PCT:
            detected.append(Trend(
                code,
                f"Recurring model error: {label} by at least {DEVIATION_SIGNIFICANT_MMOL} mmol/L "
                f"in {count} of {evaluated} forecasts",
                "warning",
            ))
    if res.clustered_episodes_count:
        detected.append(Trend(
            "CLUSTERED_EPISODES",
            f"{res.clustered_episodes_count} close risk episodes (within {EPISODE_WINDOW_HOURS} hours)",
            "warning",
        ))
    if res.isolated_episodes_count:
        detected.append(Trend(
            "ISOLATED_EPISODES",
            f"{res.isolated_episodes_count} isolated risk episodes",
            "info",
        ))
    if not detected:
        detected.append(Trend("NONE", "No relevant trend in the period", "info"))
    res.detected = detected
    return res

