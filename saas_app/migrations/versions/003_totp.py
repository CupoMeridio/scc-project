"""Secondo fattore TOTP: segreto cifrato (AES-256-GCM, chiave solo nell'IAM) e ultimo passo usato.

totp_secret_enc  segreto cifrato; presente anche durante l'attivazione, prima del primo codice;
totp_enabled     vero dopo che l'utente ha confermato un codice valido;
totp_last_step   ultimo passo di 30 secondi accettato: un codice già usato non vale di nuovo.
I permessi di saas_iam su users (migrazione 001) coprono già le nuove colonne.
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
