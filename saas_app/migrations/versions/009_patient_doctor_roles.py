"""Servizio paziente e servizio medico separati: un ruolo del database ciascuno.

- saas_patient legge il profilo del paziente senza nome ed email, i campioni e i pasti; può
  solo inserire pasti e voci di audit. Un servizio paziente compromesso non risale
  all'identità dei pazienti né modifica diete, flag o interventi.
- saas_doctor gestisce pazienti, diete, revisione dei flag e interventi; non può inserire
  pasti (le previsioni nascono solo dal servizio paziente).
- saas_clinical, il ruolo del servizio unico precedente, perde ogni permesso e viene poi
  rimosso da CloudNativePG.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "009_patient_doctor_roles"
down_revision: Union[str, None] = "008_test_account_retention"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PATIENT_COLUMNS = (
    "id, user_id, doctor_id, patient_code, diet_carb_limit_g, target_min_mmol, target_max_mmol, "
    "created_at, consent_given_at, consent_withdrawn_at"
)

GRANTS = {
    "saas_patient": [
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_patient;",
        f"GRANT SELECT ({PATIENT_COLUMNS}) ON patients TO saas_patient;",
        "GRANT SELECT (user_id, full_name) ON doctor_profiles TO saas_patient;",
        "GRANT SELECT ON cgm_readings TO saas_patient;",
        "GRANT SELECT, INSERT ON meals_predictions TO saas_patient;",
        "GRANT SELECT (id), INSERT ON audit_logs TO saas_patient;",
        "GRANT USAGE, SELECT ON SEQUENCE meals_predictions_id_seq, audit_logs_id_seq TO saas_patient;",
    ],
    "saas_doctor": [
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_doctor;",
        "GRANT SELECT, INSERT ON patients TO saas_doctor;",
        "GRANT UPDATE (diet_carb_limit_g, target_min_mmol, target_max_mmol, consent_withdrawn_at) "
        "ON patients TO saas_doctor;",
        "GRANT SELECT ON doctor_profiles, cgm_readings TO saas_doctor;",
        "GRANT SELECT, UPDATE (flag_reviewed_at) ON meals_predictions TO saas_doctor;",
        "GRANT SELECT, INSERT ON interventions TO saas_doctor;",
        "GRANT SELECT (id), INSERT ON audit_logs TO saas_doctor;",
        "GRANT USAGE, SELECT ON SEQUENCE patients_id_seq, interventions_id_seq, audit_logs_id_seq TO saas_doctor;",
    ],
}


def _role_exists(bind, name: str) -> bool:
    return bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": name}).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for role, statements in GRANTS.items():
        if _role_exists(bind, role):
            for stmt in statements:
                op.execute(sa.text(stmt))
    if _role_exists(bind, "saas_clinical"):
        op.execute(sa.text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_clinical;"))
        op.execute(sa.text("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM saas_clinical;"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for role in GRANTS:
        if _role_exists(bind, role):
            op.execute(sa.text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role};"))
            op.execute(sa.text(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role};"))
