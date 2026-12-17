"""TOTP second factor: encrypted secret (AES-256-GCM, key only in the IAM) and last used step.

totp_secret_enc  encrypted secret; present also during enrolment, before the first code;
totp_enabled     true once the user has confirmed a valid code;
totp_last_step   last accepted 30-second step: an already used code is not valid again.
The saas_iam permissions on users (migration 001) already cover the new columns.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_totp"
down_revision: Union[str, None] = "002_refresh_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("totp_secret_enc", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("totp_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("totp_last_step", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("totp_last_step")
        batch.drop_column("totp_enabled")
        batch.drop_column("totp_secret_enc")
