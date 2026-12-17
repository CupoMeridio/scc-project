"""Pseudonymised view of the forecasts, for the Champion quality check.

Every week the trainer compares the forecasts of the version in service with the glucose
measured 30 minutes later. The view holds only that (with the same pseudonym as the CGM
series), for patients with consent who are not test accounts, and no meal or patient data.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006_training_forecasts"
down_revision: Union[str, None] = "005_consent_retention"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    train_salt = os.getenv("TRAINING_PSEUDO_SALT", "default-training-pseudo-salt-override-in-k8s")
    bind.execute(sa.text("SELECT set_config('app.train_salt', :salt, true)"), {"salt": train_salt})
    op.execute(sa.text("""
        DO $$
        BEGIN
            EXECUTE format(
                'CREATE OR REPLACE VIEW v_training_forecasts AS '
                'SELECT encode(sha256((%L || '':'' || m.patient_id::text)::bytea), ''hex'') AS pseudo_patient_id, '
                'm.declared_at, m.model_version, m.forecasted_glucose_mmol, m.actual_glucose_30m_mmol '
                'FROM meals_predictions m '
                'JOIN patients p ON p.id = m.patient_id '
                'JOIN users u ON u.id = p.user_id '
                'WHERE m.outcome_code <> ''NO_RECENT_DATA'' '
                'AND m.forecasted_glucose_mmol IS NOT NULL AND m.actual_glucose_30m_mmol IS NOT NULL '
                'AND p.consent_given_at IS NOT NULL AND p.consent_withdrawn_at IS NULL '
                'AND u.is_test_account IS NOT TRUE',
                current_setting('app.train_salt')
            );
        END
        $$;
    """))
    op.execute(sa.text("REVOKE ALL ON v_training_forecasts FROM PUBLIC;"))
    if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = 'saas_trainer'")).first():
        op.execute(sa.text("GRANT SELECT ON v_training_forecasts TO saas_trainer;"))


def downgrade() -> None:
    op.execute(sa.text("DROP VIEW IF EXISTS v_training_forecasts;"))
