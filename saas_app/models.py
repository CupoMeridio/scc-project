"""
FILE: saas_app/models.py
PURPOSE: Relational ORM models, time series, token revocation and Audit Monitor.
"""

from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from saas_app.db import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class User(Base):
    """Authenticated accounts (IAM): access identity only, no clinical PII."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    provision_key: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # TOTP second factor: secret encrypted with the key that only the IAM holds.
    totp_secret_enc: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    totp_last_step: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    # Stress test and SLA monitor patient accounts: excluded from the statistics.
    is_test_account: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    patient_profile: Mapped[Optional["Patient"]] = relationship(
        "Patient",
        back_populates="user",
        foreign_keys="Patient.user_id",
        uselist=False,
    )


    @property
    def can_sign_in(self) -> bool:
        """Account enabled and not suspended: the only conditions for having a session."""
        return bool(self.is_active) and self.status == "active"

class DoctorProfile(Base):
    """Minimal personal profile of the diabetologists in the clinical Application Zone."""

    __tablename__ = "doctor_profiles"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)


class Patient(Base):
    """Clinical and personal profile of the patient, prescribed diet and assigned doctor."""

    __tablename__ = "patients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, nullable=False)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    patient_code: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    diet_carb_limit_g: Mapped[float] = mapped_column(Float, default=60.0, nullable=False)
    target_min_mmol: Mapped[float] = mapped_column(Float, default=3.9, nullable=False)
    target_max_mmol: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Consent to the processing of health data: recorded by the doctor, revocable. After the
    # withdrawal the worker discards the samples and the retention job deletes the patient's data.
    consent_given_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def has_consent(self) -> bool:
        return self.consent_given_at is not None and self.consent_withdrawn_at is None

    user: Mapped["User"] = relationship("User", back_populates="patient_profile", foreign_keys=[user_id])
    doctor: Mapped["User"] = relationship("User", foreign_keys=[doctor_id])


class Device(Base):
    """CGM device associated with a patient, with a hashed key."""

    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    patient: Mapped["Patient"] = relationship("Patient", foreign_keys=[patient_id])


class CgmReading(Base):
    """Idempotent time series of the CGM measurements every 5 minutes (RF04, RNF04)."""

    __tablename__ = "cgm_readings"
    __table_args__ = (
        UniqueConstraint("patient_id", "recorded_at", name="uq_cgm_patient_time"),
        Index("ix_cgm_patient_recorded", "patient_id", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    glucose_mmol: Mapped[float] = mapped_column(Float, nullable=False)
    insulin_u: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # I(t+1..t+6) sent by the device together with I(t): serving needs it for the model's
    # exogenous vector, because the future readings do not exist yet at request time.
    insulin_next_u: Mapped[List[float]] = mapped_column(JSON, nullable=False)
    cho_rate: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)


class MealPrediction(Base):
    """Patient meal declaration, +30 min prediction and clinical flag (RF03-RF07)."""

    __tablename__ = "meals_predictions"
    __table_args__ = (
        Index("ix_meals_patient_declared", "patient_id", "declared_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=False)
    declared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    carbs_g: Mapped[float] = mapped_column(Float, nullable=False)
    current_glucose_mmol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    forecasted_glucose_mmol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    actual_glucose_30m_mmol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # risk_class is null when the outcome is NO_RECENT_DATA: no risk class can be
    # computed without sensor data (N5), so no 0 value is made up.
    risk_class: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    outcome_code: Mapped[str] = mapped_column(String(40), nullable=False)
    outcome_message: Mapped[str] = mapped_column(Text, nullable=False)
    doctor_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # When the doctor saw the flag in the periodic review (RF09). Null = to be reviewed.
    flag_reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    model_version: Mapped[str] = mapped_column(String(32), default="1.0.0", nullable=False)


class Intervention(Base):
    """Clinical interventions recorded by the diabetologist (RF14, RF15)."""

    __tablename__ = "interventions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True, nullable=False)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    intervention_type: Mapped[str] = mapped_column(String(32), nullable=False)
    cause: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False)
    new_diet_carb_limit_g: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class RevokedToken(Base):
    """JTI blacklist for server-side revocation at logout."""

    __tablename__ = "revoked_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    jti: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RefreshToken(Base):
    """Single-use refresh token (hash only); the tokens of a session share session_id."""

    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    access_jti: Mapped[str] = mapped_column(String(64), nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class SlaMeasure(Base):
    """One SLA monitor check (forecast, device sample, model quality)."""

    __tablename__ = "sla_measures"
    # No INSERT ... RETURNING: the SLA monitor role can write but not read.
    __table_args__ = {"implicit_returning": False}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)


class AuditLog(Base):
    """Append-only Audit Monitor written atomically in the same clinical transaction."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_user_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    target_patient_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
