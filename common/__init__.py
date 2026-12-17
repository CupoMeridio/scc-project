"""Constants and clinical classification shared by training, the ML API and the SaaS backend."""

import math

# Boundaries of the 7 risk classes in mmol/L (intervals [a, b)).
CLASS_BINS = [0.0, 3.0, 3.9, 5.0, 7.8, 10.0, 13.9, float("inf")]

RISK_CLASSES = {
    1: {"label": "Severe Hypoglycemia", "range": "[0.0, 3.0) mmol/L", "alert": "CRITICAL_HYPO"},
    2: {"label": "Mild Hypoglycemia", "range": "[3.0, 3.9) mmol/L", "alert": "WARNING_HYPO"},
    3: {"label": "Low Pre-target", "range": "[3.9, 5.0) mmol/L", "alert": "NORMAL"},
    4: {"label": "Optimal Target", "range": "[5.0, 7.8) mmol/L", "alert": "OPTIMAL"},
    5: {"label": "Above Target", "range": "[7.8, 10.0) mmol/L", "alert": "ELEVATED"},
    6: {"label": "High Hyperglycemia", "range": "[10.0, 13.9) mmol/L", "alert": "WARNING_HYPER"},
    7: {"label": "Severe Hyperglycemia", "range": "[>= 13.9) mmol/L", "alert": "CRITICAL_HYPER"},
}

# 1 mmol/L of glucose = 18.018 mg/dL (molar mass 180.16 g/mol).
MMOL_TO_MGDL = 18.018


def mmol_to_mgdl(glucose_mmol: float) -> float:
    return glucose_mmol * MMOL_TO_MGDL


def classify_glucose(glucose_mmol: float) -> int:
    """
    Map continuous glucose (mmol/L) to the discrete clinical class (1..7).
    A non-finite or negative value is not a glucose reading: it raises, it gets no fallback class.
    """
    if not math.isfinite(glucose_mmol) or glucose_mmol < 0.0:
        raise ValueError(f"Invalid glucose value: {glucose_mmol!r} mmol/L.")
    for i in range(1, len(CLASS_BINS) - 1):
        if glucose_mmol < CLASS_BINS[i]:
            return i
    return len(CLASS_BINS) - 1
