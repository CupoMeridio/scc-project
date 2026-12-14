"""
FILE: saas_app/clinical.py
RUOLO: Costanti cliniche condivise, validazione risposta ML, profilo esogeno e mapping RF06/RF07.
"""

import math
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Sequence, Tuple

from pydantic import BaseModel, Field

from common import classify_glucose, mmol_to_mgdl


class MlPredictResponse(BaseModel):
    """Contratto validato della risposta proveniente dal servizio ONNX."""

    patient_id: str
    current_glucose_mmol_l: float = Field(..., ge=1.0, le=35.0)
    forecasted_glucose_mmol_l: float = Field(..., ge=1.0, le=35.0)
    risk_class: int = Field(..., ge=1, le=7)
    model_version: str = "1.0.0"


def range_cutoff(range_name: Literal["week", "month", "year"]) -> datetime:
    """Calcola la data iniziale UTC per le finestre storiche settimanale, mensile e annuale."""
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
    Mappa la predizione nei 4 macro-esiti clinici (RF06, RF07) rispettando
    sia le soglie internazionali (7 classi) sia i target personalizzati dal diabetologo.
    Ritorna: (risk_class, outcome_code, outcome_message, doctor_flag)
    """
    cls = classify_glucose(forecast_mmol)

    if cls in (1, 2) or forecast_mmol < target_min_mmol:
        return (
            cls,
            "RISK_OF_HYPOGLYCEMIA",
            (
                f"Quantità insufficiente o rischio ipoglicemia: previsione a +30 min pari a "
                f"{forecast_mmol:.2f} mmol/L ({mmol_to_mgdl(forecast_mmol):.0f} mg/dL, "
                f"soglia minima {target_min_mmol:.1f} mmol/L). Segnalato per revisione medica."
            ),
            True,
        )
    if cls in (6, 7) or forecast_mmol >= target_max_mmol:
        return (
            cls,
            "RISK_OF_HYPERGLYCEMIA",
            (
                f"Quantità eccessiva o rischio iperglicemia: previsione a +30 min pari a "
                f"{forecast_mmol:.2f} mmol/L ({mmol_to_mgdl(forecast_mmol):.0f} mg/dL, "
                f"soglia massima {target_max_mmol:.1f} mmol/L). Segnalato per revisione medica."
            ),
            True,
        )
    if carbs_g > diet_limit_g:
        return (
            cls,
            "PROCEED_WITH_WARNING",
            (
                f"Carboidrati superiori alla dieta ({carbs_g:.0f} g > {diet_limit_g:.0f} g), "
                "ma la previsione a +30 min resta nei target. Puoi procedere con cautela."
            ),
            False,
        )
    if cls in (3, 5):
        return (
            cls,
            "PROCEED_WITH_WARNING",
            (
                f"Previsione a +30 min ai margini dell'intervallo ottimale ({forecast_mmol:.2f} mmol/L). "
                "Puoi procedere con cautela."
            ),
            False,
        )
    return (
        cls,
        "PROCEED_REGULAR",
        (
            f"Tutto regolare: la previsione a +30 min ({forecast_mmol:.2f} mmol/L / "
            f"{mmol_to_mgdl(forecast_mmol):.0f} mg/dL) rientra nei limiti della dieta."
        ),
        False,
    )


# Modello di assorbimento intestinale di Hovorka (2004), con i parametri usati per
# generare le colonne CHO(t..t+6) del dataset OhioT1DM su cui è addestrato il modello.
# Ricavati per deconvoluzione dai CSV di training dei 12 pazienti: la forma
# t*exp(-t/tmax) ha tmax = 40 min per tutti, e ogni pasto ricostruito con
# AG = 0.8 e passo 5 min riproduce la serie del CSV con errore < 1e-6
# (es. paziente 540: pasto da 57 g). Vedi tests/test_saas_api.py.
HOVORKA_TMAX_MIN = 40.0      # tempo al picco di assorbimento (min)
HOVORKA_AG = 0.8             # biodisponibilità dei carboidrati
HOVORKA_STEP_MIN = 5.0       # passo di campionamento del dataset (min)
# Oltre 6 ore il contributo di un pasto è trascurabile (< 0.1% del picco).
HOVORKA_MEMORY_MIN = 360.0
FORECAST_STEPS = 6           # orizzonte +30 min = 6 passi da 5 min
# Valore CHO massimo accettato dal servizio di previsione (app/schemas.py, CHO_RATE_MAX): nel
# dataset di training il massimo è circa 6.5, oltre 15 il modello lavorerebbe su valori mai visti.
CHO_RATE_MAX = 15.0


def hovorka_cho_rate(carbs_g: float, minutes_since_meal: float) -> float:
    """
    Valore CHO, nella stessa scala delle colonne CHO(t+k) del dataset, di un pasto
    da `carbs_g` grammi dopo `minutes_since_meal` minuti:
        CHO(t) = carbs_g * AG * step * t * exp(-t / tmax) / tmax^2
    Vale 0 per t <= 0 (pasto non ancora assunto).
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
    True se un valore CHO(t..t+6) del vettore esogeno supera CHO_RATE_MAX: succede quando i
    pasti dichiarati nelle ultime ore si sommano oltre l'intervallo del modello. Un pasto
    singolo non ci arriva (300 g, il massimo dichiarabile, vale al più circa 11): servono più
    di circa 400 g in un'ora o due, per esempio due pasti da 300 g a 40 minuti di distanza.
    Il servizio di previsione rifiuterebbe il vettore.
    """
    return any(v > CHO_RATE_MAX for v in exogenous_inputs[1::2])


def build_exogenous_vector(
    carbs_g: float,
    insulin_profile_u: Sequence[float],
    previous_meals: Sequence[Tuple[float, float]] = (),
) -> List[float]:
    """
    Costruisce il vettore esogeno [I(t), CHO(t), I(t+1..6), CHO(t+1..6)].

    - Carboidrati: unico dato dichiarato dal paziente (RF03). I grammi sono convertiti
      nel profilo di assorbimento di Hovorka con gli stessi parametri del dataset di
      training (vedi `hovorka_cho_rate`): il pasto è assunto all'istante t, quindi
      CHO(t+k) è il valore del profilo dopo 5*k minuti.
    - Pasti precedenti: `previous_meals` è una lista di (carbs_g, minuti trascorsi).
      Come nel dataset, i profili si sommano, quindi la coda di assorbimento dei
      pasti dichiarati nelle ultime ore entra in CHO(t..t+6).
    - Insulina: `insulin_profile_u` = [I(t), I(t+1..t+6)], come lo comunica il dispositivo
      del paziente con l'ultima lettura (§1.4; `cgm_readings.insulin_u` e `insulin_next_u`).
      Nel progetto il dispositivo è simulato e i 7 valori sono quelli della stessa riga del
      CSV OhioT1DM da cui arriva G(t), quindi coincidono con quelli visti in training.
      Il paziente non inserisce insulina e il sistema non ne inventa.
      Ipotesi dichiarata: il bolo del pasto è erogato e registrato dal dispositivo al
      momento della dichiarazione, quindi il suo effetto è già nel profilo comunicato.
    """
    if len(insulin_profile_u) != FORECAST_STEPS + 1:
        raise ValueError(
            f"insulin_profile_u deve avere {FORECAST_STEPS + 1} valori: I(t), I(t+1..t+{FORECAST_STEPS})."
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
