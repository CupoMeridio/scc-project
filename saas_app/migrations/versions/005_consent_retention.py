"""Patient consent and daily retention job.

- patients.consent_given_at: recorded by the doctor when registering the patient.
  Existing rows get it equal to created_at: registration before this
  migration required the consent collected by the center.
- patients.consent_withdrawn_at: withdrawal; from that moment the worker discards the samples and the
  retention job deletes all the patient's data.
- The pseudonymised training view contains only patients with consent who are not test accounts.
- saas_retention role: can only delete (reading the columns needed to pick the
  rows) and write every deletion of personal data to the audit log.
- The cleanup of revoked tokens and expired refresh tokens moves from the worker to the retention job.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_consent_retention"
down_revision: Union[str, None] = "004_aggregation_job"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("patients") as batch:
        batch.add_column(sa.Column("consent_given_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("consent_withdrawn_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(sa.text("UPDATE patients SET consent_given_at = created_at WHERE consent_given_at IS NULL;"))

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Pseudonymised view: same columns (the trainer permissions stay), only patients
    # with valid consent who are not test accounts. The data past the retention period is deleted
    # every day by the retention job.
    train_salt = os.getenv("TRAINING_PSEUDO_SALT", "default-training-pseudo-salt-override-in-k8s")
    bind.execute(sa.text("SELECT set_config('app.train_salt', :salt, true)"), {"salt": train_salt})
    op.execute(sa.text("""
        DO $$
        BEGIN
            EXECUTE format(
                'CREATE OR REPLACE VIEW v_training_cgm_series AS '
                'SELECT encode(sha256((%L || '':'' || c.patient_id::text)::bytea), ''hex'') AS pseudo_patient_id, '
                'c.recorded_at, c.glucose_mmol, c.insulin_u, c.cho_rate '
                'FROM cgm_readings c '
                'JOIN patients p ON p.id = c.patient_id '
                'JOIN users u ON u.id = p.user_id '
                'WHERE p.consent_given_at IS NOT NULL AND p.consent_withdrawn_at IS NULL '
                'AND u.is_test_account IS NOT TRUE',
                current_setting('app.train_salt')
            );
        END
        $$;
    """))

    def _grant_if_exists(role_name: str, statements: Sequence[str]) -> None:
        if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role_name}).first():
            for stmt in statements:
                op.execute(sa.text(stmt))

    # The worker reads the consent and no longer deletes expired tokens.
    _grant_if_exists("saas_worker", [
        "GRANT SELECT (consent_given_at, consent_withdrawn_at) ON patients TO saas_worker;",
        "REVOKE ALL ON revoked_tokens, refresh_tokens FROM saas_worker;",
    ])
    _grant_if_exists("saas_retention", [
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_retention;",
        "GRANT SELECT (id, patient_id, recorded_at), DELETE ON cgm_readings TO saas_retention;",
        "GRANT SELECT (id, patient_id, declared_at), DELETE ON meals_predictions TO saas_retention;",
        "GRANT SELECT (id, patient_id), DELETE ON interventions TO saas_retention;",
        "GRANT SELECT (id, patient_id), DELETE ON devices TO saas_retention;",
        "GRANT SELECT (id, user_id, consent_withdrawn_at), DELETE ON patients TO saas_retention;",
        "GRANT SELECT (id), DELETE ON users TO saas_retention;",
        "GRANT SELECT (id, user_id, expires_at), DELETE ON refresh_tokens TO saas_retention;",
        "GRANT SELECT (id, expires_at), DELETE ON revoked_tokens TO saas_retention;",
        "GRANT SELECT (id), INSERT ON audit_logs TO saas_retention;",
        "GRANT USAGE, SELECT ON SEQUENCE audit_logs_id_seq TO saas_retention;",
    ])


def downgrade() -> None:
    raise NotImplementedError("Migration 005 is not reversible: restore from backup.")
