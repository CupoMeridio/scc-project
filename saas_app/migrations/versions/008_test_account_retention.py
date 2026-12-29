"""Short retention for the test accounts.

The SLA monitor patient declares a meal every 30 seconds: with the retention of real
data (one year) it would pile up about a million rows with no clinical value. The retention
job deletes the samples and meals of the test accounts after a few days; to
recognise them it reads only the users.is_test_account column.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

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
