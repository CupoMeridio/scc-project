"""
FILE: saas_app/clinical.py
PURPOSE: Shared clinical constants, ML response validation, exogenous profile and RF06/RF07 mapping.
"""

import math
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Sequence, Tuple

from pydantic import BaseModel, Field

from common import classify_glucose, mmol_to_mgdl


class MlPredictResponse(BaseModel):
    """Validated contract of the response coming from the ONNX service."""

    patient_id: str
    current_glucose_mmol_l: float = Field(..., ge=1.0, le=35.0)
    forecasted_glucose_mmol_l: float = Field(..., ge=1.0, le=35.0)
    risk_class: int = Field(..., ge=1, le=7)
    model_version: str = "1.0.0"


def range_cutoff(range_name: Literal["week", "month", "year"]) -> datetime:
    """Compute the initial UTC date for the weekly, monthly and yearly history windows."""
    days = {"week": 7, "month": 30, "year": 365}[range_name]
    return datetime.now(timezone.utc) - timedelta(days=days)


def map_prediction_to_outcome(
    forecast_mmol: float,
    carbs_g: float,
    diet_limit_g: float,
    target_min_mmol: float = 3.9,
    target_max_mmol: float = 10.0,
) -> Tuple[int, str, str, bool]:
    """
    Map the prediction to the 4 clinical macro-outcomes (RF06, RF07) honouring
    both the international thresholds (7 classes) and the targets personalised by the diabetologist.
    Returns: (risk_class, outcome_code, outcome_message, doctor_flag)
    """
    cls = classify_glucose(forecast_mmol)

    if cls in (1, 2) or forecast_mmol < target_min_mmol:
        return (
            cls,
            "RISK_OF_HYPOGLYCEMIA",
            (
                f"Insufficient amount or risk of hypoglycemia: the +30 min forecast is "
                f"{forecast_mmol:.2f} mmol/L ({mmol_to_mgdl(forecast_mmol):.0f} mg/dL, "
                f"minimum threshold {target_min_mmol:.1f} mmol/L). Flagged for medical review."
            ),
            True,
        )
    if cls in (6, 7) or forecast_mmol >= target_max_mmol:
        return (
            cls,
            "RISK_OF_HYPERGLYCEMIA",
            (
                f"Excessive amount or risk of hyperglycemia: the +30 min forecast is "
                f"{forecast_mmol:.2f} mmol/L ({mmol_to_mgdl(forecast_mmol):.0f} mg/dL, "
                f"maximum threshold {target_max_mmol:.1f} mmol/L). Flagged for medical review."
            ),
            True,
        )
    if carbs_g > diet_limit_g:
        return (
            cls,
            "PROCEED_WITH_WARNING",
            (
                f"Carbohydrates above the diet ({carbs_g:.0f} g > {diet_limit_g:.0f} g), "
                "but the +30 min forecast stays within the targets. You can proceed with caution."
            ),
            False,
        )
    if cls in (3, 5):
        return (
            cls,
            "PROCEED_WITH_WARNING",
            (
                f"+30 min forecast at the edge of the optimal range ({forecast_mmol:.2f} mmol/L). "
                "You can proceed with caution."
            ),
            False,
        )
    return (
        cls,
        "PROCEED_REGULAR",
        (
            f"All good: the +30 min forecast ({forecast_mmol:.2f} mmol/L / "
            f"{mmol_to_mgdl(forecast_mmol):.0f} mg/dL) is within the diet limits."
        ),
        False,
    )


# Hovorka (2004) gut absorption model, with the parameters used to generate the
# CHO(t..t+6) columns of the OhioT1DM dataset the model is trained on.
# Derived by deconvolution from the training CSVs of the 12 patients: the shape
# t*exp(-t/tmax) has tmax = 40 min for all of them, and each meal rebuilt with
# AG = 0.8 and a 5 min step reproduces the CSV series with error < 1e-6
# (e.g. patient 540: 57 g meal). See tests/test_saas_api.py.
HOVORKA_TMAX_MIN = 40.0      # time to absorption peak (min)
HOVORKA_AG = 0.8             # carbohydrate bioavailability
HOVORKA_STEP_MIN = 5.0       # dataset sampling step (min)
# Beyond 6 hours the contribution of a meal is negligible (< 0.1% of the peak).
HOVORKA_MEMORY_MIN = 360.0
FORECAST_STEPS = 6           # +30 min horizon = 6 steps of 5 min
# Maximum CHO value accepted by the prediction service (app/schemas.py, CHO_RATE_MAX): in the
# training dataset the maximum is about 6.5; beyond 15 the model would work on values it never saw.
CHO_RATE_MAX = 15.0


def hovorka_cho_rate(carbs_g: float, minutes_since_meal: float) -> float:
    """
    CHO value, on the same scale as the CHO(t+k) columns of the dataset, of a meal
    of `carbs_g` grams after `minutes_since_meal` minutes:
        CHO(t) = carbs_g * AG * step * t * exp(-t / tmax) / tmax^2
    It is 0 for t <= 0 (meal not yet eaten).
    """
    t = float(minutes_since_meal)
    if t <= 0.0 or carbs_g <= 0.0:
        return 0.0
    return (
        carbs_g * HOVORKA_AG * HOVORKA_STEP_MIN
        * t * math.exp(-t / HOVORKA_TMAX_MIN) / HOVORKA_TMAX_MIN ** 2
    )


def carb_load_exceeds_model_range(exogenous_inputs: Sequence[float]) -> bool:
    """
    True if a CHO(t..t+6) value of the exogenous vector exceeds CHO_RATE_MAX: this happens when
    the meals declared in the last hours add up beyond the model's range. A single meal
    does not get there (300 g, the maximum that can be declared, is worth at most about 11): it takes more
    than about 400 g in an hour or two, for example two 300 g meals 40 minutes apart.
    The prediction service would reject the vector.
    """
    return any(v > CHO_RATE_MAX for v in exogenous_inputs[1::2])


def build_exogenous_vector(
    carbs_g: float,
    insulin_profile_u: Sequence[float],
    previous_meals: Sequence[Tuple[float, float]] = (),
) -> List[float]:
    """
    Build the exogenous vector [I(t), CHO(t), I(t+1..6), CHO(t+1..6)].

    - Carbohydrates: the only data declared by the patient (RF03). The grams are converted
      into the Hovorka absorption profile with the same parameters as the training
      dataset (see `hovorka_cho_rate`): the meal is eaten at instant t, so
      CHO(t+k) is the profile value after 5*k minutes.
    - Previous meals: `previous_meals` is a list of (carbs_g, minutes elapsed).
      As in the dataset, the profiles add up, so the absorption tail of the
      meals declared in the last hours enters CHO(t..t+6).
    - Insulin: `insulin_profile_u` = [I(t), I(t+1..t+6)], as the patient's device
      sends it with the latest reading (§1.4; `cgm_readings.insulin_u` and `insulin_next_u`).
      In the project the device is simulated and the 7 values come from the same row of the
      OhioT1DM CSV as G(t), so they match those seen in training.
      The patient does not enter insulin and the system does not make it up.
      Declared assumption: the meal bolus is delivered and recorded by the device at the
      time of the declaration, so its effect is already in the transmitted profile.
    """
    if len(insulin_profile_u) != FORECAST_STEPS + 1:
        raise ValueError(
            f"insulin_profile_u must have {FORECAST_STEPS + 1} values: I(t), I(t+1..t+{FORECAST_STEPS})."
        )
    ins_steps = [round(max(0.0, min(100.0, float(v))), 3) for v in insulin_profile_u]
    meals = [(max(0.0, carbs_g), 0.0)] + [
        (max(0.0, g), max(0.0, ago))
        for g, ago in previous_meals
        if ago < HOVORKA_MEMORY_MIN
    ]

    exog: List[float] = []
    for k in range(FORECAST_STEPS + 1):
        offset = k * HOVORKA_STEP_MIN
        cho = sum(hovorka_cho_rate(g, ago + offset) for g, ago in meals)
        exog.extend([ins_steps[k], round(cho, 4)])
    return exog
