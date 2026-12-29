"""
FILE: tests/test_trends.py
PURPOSE: RF11/RF12 — forecast/measurement deviations and patient trends (pure functions).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from saas_app.trends import analyze_trends, compute_deviations

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
_ids = iter(range(1, 10_000))


def meal(hours=0.0, carbs=40.0, forecast=7.0, actual=7.0, outcome="PROCEED_REGULAR", flag=False):
    return SimpleNamespace(
        id=next(_ids),
        declared_at=T0 + timedelta(hours=hours),
        carbs_g=carbs,
        forecasted_glucose_mmol=forecast,
        actual_glucose_30m_mmol=actual,
        outcome_code=outcome,
        doctor_flag=flag,
    )


def codes(analysis):
    return [t.code for t in analysis.detected]


def test_deviation_is_forecast_minus_actual_at_plus_30_min():
    m = meal(forecast=8.0, actual=6.2)
    (dev,) = compute_deviations([m])
    assert dev.deviation_mmol == 1.8
    assert dev.significant
    assert dev.target_at == m.declared_at + timedelta(minutes=30)


def test_small_deviation_in_same_class_is_not_significant():
    (dev,) = compute_deviations([meal(forecast=7.0, actual=6.2)])
    assert not dev.significant


def test_small_deviation_across_clinical_zones_is_significant():
    # 3.8 is hypoglycemia, 4.3 is not: the difference is small but it changes the clinical decision.
    (dev,) = compute_deviations([meal(forecast=4.3, actual=3.8)])
    assert abs(dev.deviation_mmol) < 1.5
    assert dev.significant


def test_zones_follow_patient_targets_not_the_seven_classes():
    # 7.7 and 7.9 are in different classes (boundary 7.8) but both in target: not significant.
    (dev,) = compute_deviations([meal(forecast=7.7, actual=7.9)])
    assert not dev.significant
    # With a personalised target at 7.8 the same gap crosses the hyperglycemia threshold.
    (dev,) = compute_deviations([meal(forecast=7.7, actual=7.9)], target_min_mmol=3.9, target_max_mmol=7.8)
    assert dev.significant


def test_meals_without_pair_or_without_recent_data_are_skipped():
    meals = [
        meal(actual=None),
        meal(forecast=None),
        meal(outcome="NO_RECENT_DATA"),
        meal(hours=2),
    ]
    assert len(compute_deviations(meals)) == 1


def test_frequent_carbs_above_and_below_diet():
    meals = [meal(hours=i, carbs=c) for i, c in enumerate([80, 80, 10, 10, 40, 40])]
    a = analyze_trends(meals, diet_limit_g=60)
    assert a.above_diet_meals_pct == 33.3
    assert a.below_diet_meals_pct == 33.3
    assert {"FREQUENT_ABOVE_DIET", "FREQUENT_BELOW_DIET"} <= set(codes(a))


def test_recurring_model_error_needs_repetition_and_share():
    # Two overestimations out of 3: below the 3-repetition threshold, no model trend.
    few = [meal(i, forecast=9.0, actual=7.0) for i in range(2)] + [meal(5)]
    assert "RECURRING_OVERESTIMATION" not in codes(analyze_trends(few, 60))

    # Three underestimations out of 4 verifiable forecasts: recurring error.
    many = [meal(i * 30, forecast=6.0, actual=8.0) for i in range(3)] + [meal(200)]
    a = analyze_trends(many, 60)
    assert a.underestimation_count == 3
    assert "RECURRING_UNDERESTIMATION" in codes(a)
    assert "RECURRING_OVERESTIMATION" not in codes(a)


def test_isolated_vs_clustered_risk_episodes():
    meals = [
        meal(0, flag=True),
        meal(5, flag=True),      # within 24 hours of the previous one: clustered
        meal(100, flag=True),    # isolated
        meal(101, flag=False),   # not a risk episode
    ]
    a = analyze_trends(meals, 60)
    assert (a.isolated_episodes_count, a.clustered_episodes_count) == (1, 2)
    assert "CLUSTERED_EPISODES" in codes(a)
    assert "ISOLATED_EPISODES" in codes(a)


def test_no_trend_when_nothing_relevant():
    assert codes(analyze_trends([meal(0), meal(30)], 60)) == ["NONE"]
    assert codes(analyze_trends([], 60)) == ["NONE"]
