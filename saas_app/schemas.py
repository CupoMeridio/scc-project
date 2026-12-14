"""
FILE: saas_app/schemas.py
RUOLO: Schemi Pydantic v2 con validazione limite 72 byte bcrypt e normalizzazione UTC.
"""

from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _check_bcrypt_length(password: str) -> str:
    if len(password.encode("utf-8")) > 72:
        raise ValueError("La password non può superare 72 byte UTF-8.")
    return password


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, v: str) -> str:
        return _check_bcrypt_length(v)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=72)
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def validate_password_bytes(cls, v: str) -> str:
        return _check_bcrypt_length(v)


class UserInfo(BaseModel):
    id: int
    username: str
    role: Literal["patient", "doctor", "manager"]
    patient_code: Optional[str] = None
    must_change_password: bool = False
    totp_enabled: bool = False
    mfa_setup_required: bool = False


class TokenResponse(BaseModel):
    """Login completo (user presente) oppure in attesa del codice TOTP (mfa_required)."""

    mfa_required: bool = False
    expires_in_minutes: Optional[int] = None
    user: Optional[UserInfo] = None


class TotpCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^\d{6}$")


class TotpDisableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(..., min_length=1, max_length=128)
    code: str = Field(..., pattern=r"^\d{6}$")


class TotpSetupResponse(BaseModel):
    otpauth_uri: str
    qr_svg_data_uri: str


class MealDeclareRequest(BaseModel):
    """Il paziente dichiara solo i carboidrati (RF03): ogni altro campo viene rifiutato (422)."""

    model_config = ConfigDict(extra="forbid")

    carbs_g: float = Field(..., ge=0.0, le=300.0, description="Carboidrati del pasto in grammi")


class MealDeclareResponse(BaseModel):
    meal_id: int
    declared_at: datetime
    carbs_g: float
    diet_carb_limit_g: float
    # Nulli quando l'esito è NO_RECENT_DATA: nessun valore inventato (N5).
    current_glucose_mmol_l: Optional[float] = None
    current_glucose_mg_dl: Optional[float] = None
    forecasted_glucose_mmol_l: Optional[float] = None
    forecasted_glucose_mg_dl: Optional[float] = None
    risk_class: Optional[int] = None
    outcome_code: str
    outcome_message: str
    doctor_flag: bool
    model_version: str


class CgmPoint(BaseModel):
    # from_attributes: un CgmReading ORM si converte direttamente in CgmPoint
    # (CgmPoint.model_validate(reading)) senza ripetere la mappatura dei campi.
    model_config = ConfigDict(from_attributes=True)

    recorded_at: datetime
    glucose_mmol: float
    insulin_u: float
    cho_rate: float


class MealHistoryItem(BaseModel):
    # from_attributes: un MealPrediction ORM si converte con MealHistoryItem.model_validate(meal).
    model_config = ConfigDict(from_attributes=True)

    id: int
    declared_at: datetime
    carbs_g: float
    # Nulli quando l'esito è NO_RECENT_DATA: nessun valore inventato (N5).
    current_glucose_mmol: Optional[float] = None
    forecasted_glucose_mmol: Optional[float] = None
    actual_glucose_30m_mmol: Optional[float] = None
    risk_class: Optional[int] = None
    outcome_code: str
    outcome_message: str
    doctor_flag: bool
    # Nullo finché il medico non ha visto il flag (RF09).
    flag_reviewed_at: Optional[datetime] = None


class PatientSummaryResponse(BaseModel):
    patient_code: str
    full_name: str
    doctor_name: str
    diet_carb_limit_g: float
    target_min_mmol: float
    target_max_mmol: float
    latest_glucose_mmol: Optional[float] = None
    latest_glucose_mg_dl: Optional[float] = None
    latest_reading_at: Optional[datetime] = None
    total_meals_recorded: int
    flagged_events_count: int


class PatientHistoryResponse(BaseModel):
    range: Literal["week", "month", "year"]
    diet_carb_limit_g: float
    readings: List[CgmPoint]
    meals: List[MealHistoryItem]


class DoctorPatientItem(BaseModel):
    patient_id: int
    patient_code: str
    full_name: str
    diet_carb_limit_g: float
    latest_glucose_mmol: Optional[float] = None
    latest_outcome: Optional[str] = None
    active_flags_count: int
    status_color: Literal["green", "orange", "red"]
    status_summary: str
    # Consenso revocato: i dati del paziente saranno cancellati dal job di retention.
    consent_withdrawn: bool = False


class InterventionItem(BaseModel):
    id: int
    created_at: datetime
    intervention_type: str
    cause: str
    notes: str
    new_diet_carb_limit_g: Optional[float] = None


class DeviationItem(BaseModel):
    """RF11: confronto puntuale tra previsione e glicemia misurata a +30 minuti."""

    model_config = ConfigDict(from_attributes=True)

    meal_id: int
    declared_at: datetime
    target_at: datetime
    forecasted_glucose_mmol: float
    actual_glucose_30m_mmol: float
    deviation_mmol: float  # previsto - misurato: positivo = sovrastima
    significant: bool


class TrendItem(BaseModel):
    """RF12: trend rilevato nel periodo."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    label: str
    severity: Literal["info", "warning"]


class PatientTrendSummary(BaseModel):
    # Nullo finché non esiste almeno una coppia previsione/reale (P9): non si inventa 0.0.
    mean_prediction_error_mmol: Optional[float] = None
    model_bias_label: str
    above_diet_meals_pct: float
    below_diet_meals_pct: float
    meal_regularity_per_day: float
    flagged_events_count: int
    evaluated_predictions: int
    significant_deviations_count: int
    overestimation_count: int
    underestimation_count: int
    isolated_episodes_count: int
    clustered_episodes_count: int
    detected_trends: List[TrendItem]


class DoctorPatientDetailResponse(BaseModel):
    patient_id: int
    patient_code: str
    full_name: str
    email: str
    diet_carb_limit_g: float
    target_min_mmol: float
    target_max_mmol: float
    range: Literal["week", "month", "year"]
    readings: List[CgmPoint]
    meals: List[MealHistoryItem]
    # Flag non ancora visti dal medico, di qualsiasi periodo: la revisione non dipende
    # dall'intervallo scelto per il grafico (RF09).
    pending_flags: List[MealHistoryItem]
    deviations: List[DeviationItem]
    interventions: List[InterventionItem]
    trends: PatientTrendSummary


class ReviewFlagsRequest(BaseModel):
    """Flag da segnare come visti: elenco di pasti, oppure nessun elenco per tutti quelli in attesa."""

    model_config = ConfigDict(extra="forbid")

    meal_ids: Optional[List[int]] = Field(default=None, min_length=1, max_length=500)


class ReviewFlagsResponse(BaseModel):
    reviewed: int
    pending_flags_count: int


class RegisterPatientRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    email: str = Field(..., min_length=5, max_length=120)
    full_name: str = Field(..., min_length=2, max_length=120)
    patient_code: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    diet_carb_limit_g: float = Field(default=60.0, ge=10.0, le=300.0)
    target_min_mmol: float = Field(default=3.9, ge=2.5, le=6.0)
    target_max_mmol: float = Field(default=10.0, ge=6.0, le=18.0)
    # Il medico dichiara di aver raccolto il consenso del paziente: senza, nessuna registrazione.
    consent_confirmed: Literal[True]


class RegisterPatientResponse(DoctorPatientItem):
    """Esito della registrazione: include la password temporanea mostrata una sola volta."""

    temporary_password: str


class UpdateDietRequest(BaseModel):
    diet_carb_limit_g: float = Field(..., ge=10.0, le=300.0)
    target_min_mmol: Optional[float] = Field(default=None, ge=2.5, le=6.0)
    target_max_mmol: Optional[float] = Field(default=None, ge=6.0, le=18.0)


class CreateInterventionRequest(BaseModel):
    intervention_type: Literal["reminder", "diet_change"]
    cause: Literal["model_error", "patient_behavior"]
    notes: str = Field(..., min_length=3, max_length=1000)
    new_diet_carb_limit_g: Optional[float] = Field(default=None, ge=10.0, le=300.0)


class WeeklyInterventionsPoint(BaseModel):
    week_label: str
    total_interventions: int
    model_error_count: int
    patient_behavior_count: int


class PodMetricSummary(BaseModel):
    instance_id: str
    service_status: str
    uptime_seconds: float
    total_predictions: int
    error_rate: float
    avg_process_latency_ms: float
    max_process_latency_ms: float
    sla_compliance_rate: float


class SlaMonitorSummary(BaseModel):
    """Misure dell'SLA monitor nelle ultime ore (percorso della previsione attraverso il gateway)."""

    window_hours: int
    forecast_checks: int
    forecast_availability_pct: Optional[float] = None
    forecast_p95_ms: Optional[float] = None
    forecast_p99_ms: Optional[float] = None
    ingest_checks: int
    ingest_ok_pct: Optional[float] = None
    last_check_at: Optional[datetime] = None
    # Ultimo controllo settimanale del Champion: ok, alert, insufficient_data o unknown.
    model_quality_status: str = "unknown"


class ManagerDashboardResponse(BaseModel):
    total_patients: int
    total_doctors: int
    total_meals_predictions: int
    total_flagged_events: int
    total_interventions: int
    interventions_by_model_error: int
    interventions_by_patient_behavior: int
    # Nullo finché non esiste almeno una coppia previsione/reale (P9): non si inventa 0.0.
    avg_prediction_mae_mmol: Optional[float] = None
    avg_meals_per_patient_per_day: float
    weekly_interventions: List[WeeklyInterventionsPoint]
    aggregated_risk_distribution: Dict[str, int]
    # Istante in cui la vista aggregata è stata generata (punto 12): i dati non sono in tempo reale.
    aggregates_generated_at: Optional[datetime] = None
    # Vero se il centro ha meno di 5 pazienti: le statistiche non vengono mostrate.
    small_group_suppressed: bool = False
    service_available: bool
    ml_pods_online: int
    avg_ml_latency_ms: float
    overall_sla_compliance_rate: float
    overall_error_rate: float
    ml_pods: List[PodMetricSummary]
    sla_monitor: Optional[SlaMonitorSummary] = None


class CgmIngestRequest(BaseModel):
    patient_code: Optional[str] = Field(default=None, min_length=1, max_length=32)
    glucose_mmol: float = Field(..., ge=1.0, le=35.0)
    insulin_u: float = Field(default=0.0, ge=0.0, le=100.0)
    # Profilo di insulina dei prossimi 30 minuti, I(t+1..t+6), calcolato dal dispositivo
    # del paziente (§1.4) dalle dosi già erogate. Nel progetto il dispositivo è simulato:
    # i valori sono quelli della stessa riga del CSV OhioT1DM da cui arriva G(t).
    insulin_next_u: List[float] = Field(..., min_length=6, max_length=6)
    cho_rate: float = Field(default=0.0, ge=0.0, le=15.0)
    recorded_at: Optional[datetime] = None

    @field_validator("insulin_next_u")
    @classmethod
    def check_insulin_range(cls, values: List[float]) -> List[float]:
        if any(v < 0.0 or v > 100.0 for v in values):
            raise ValueError("Ogni valore di insulin_next_u deve essere tra 0 e 100.")
        return values

    @field_validator("recorded_at")
    @classmethod
    def normalize_utc(cls, dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)


class CgmIngestResponse(BaseModel):
    status: str
    patient_code: str
    recorded_at: datetime
