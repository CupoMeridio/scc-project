"""Conservazione breve per gli account di test.

Il paziente dell'SLA monitor dichiara un pasto ogni 30 secondi: con la conservazione dei
dati reali (un anno) accumulerebbe circa un milione di righe senza valore clinico. Il job
di retention cancella i campioni e i pasti degli account di test dopo pochi giorni; per
riconoscerli legge la sola colonna users.is_test_account.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "008_test_account_retention"
down_revision: Union[str, None] = "007_sla_measures"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = 'saas_retention'")).first():
        op.execute(sa.text("GRANT SELECT (is_test_account) ON users TO saas_retention;"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql" and bind.execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = 'saas_retention'")
    ).first():
        op.execute(sa.text("REVOKE SELECT (is_test_account) ON users FROM saas_retention;"))
