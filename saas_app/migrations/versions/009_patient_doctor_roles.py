"""Separate patient service and doctor service: one database role each.

- saas_patient reads the patient profile without name and email, the samples and the meals; it can
  only insert meals and audit entries. A compromised patient service cannot trace back
  the patients' identity or modify diets, flags or interventions.
- saas_doctor manages patients, diets, flag review and interventions; it cannot insert
  meals (forecasts originate only from the patient service).
- saas_clinical, the role of the former single service, loses every permission and is then
  removed by CloudNativePG.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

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
