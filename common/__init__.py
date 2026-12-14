"""Costanti e classificazione clinica condivise tra training, ML API e SaaS backend."""

import math

# Confini delle 7 classi di rischio in mmol/L (intervalli [a, b)).
CLASS_BINS = [0.0, 3.0, 3.9, 5.0, 7.8, 10.0, 13.9, float("inf")]

RISK_CLASSES = {
    1: {"label": "Ipoglicemia Severa", "range": "[0.0, 3.0) mmol/L", "alert": "CRITICAL_HYPO"},
    2: {"label": "Ipoglicemia Lieve", "range": "[3.0, 3.9) mmol/L", "alert": "WARNING_HYPO"},
    3: {"label": "Pre-target Basso", "range": "[3.9, 5.0) mmol/L", "alert": "NORMAL"},
    4: {"label": "Target Ottimale", "range": "[5.0, 7.8) mmol/L", "alert": "OPTIMAL"},
    5: {"label": "Sopra Target", "range": "[7.8, 10.0) mmol/L", "alert": "ELEVATED"},
    6: {"label": "Iperglicemia Elevata", "range": "[10.0, 13.9) mmol/L", "alert": "WARNING_HYPER"},
    7: {"label": "Iperglicemia Grave", "range": "[>= 13.9) mmol/L", "alert": "CRITICAL_HYPER"},
}

# 1 mmol/L di glucosio = 18.018 mg/dL (massa molare 180.16 g/mol).
MMOL_TO_MGDL = 18.018


def mmol_to_mgdl(glucose_mmol: float) -> float:
    return glucose_mmol * MMOL_TO_MGDL


def classify_glucose(glucose_mmol: float) -> int:
    """
    Mappa la glicemia continua (mmol/L) nella classe clinica discreta (1..7).
    Un valore non finito o negativo non è una glicemia: errore, non una classe di ripiego.
    """
    if not math.isfinite(glucose_mmol) or glucose_mmol < 0.0:
        raise ValueError(f"Glicemia non valida: {glucose_mmol!r} mmol/L.")
    for i in range(1, len(CLASS_BINS) - 1):
        if glucose_mmol < CLASS_BINS[i]:
            return i
    return len(CLASS_BINS) - 1
