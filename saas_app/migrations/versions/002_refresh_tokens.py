"""Refresh token monouso per le sessioni (15 minuti di accesso, sessione al massimo 8 ore).

Ogni riga è un refresh token, conservato solo come hash SHA-256. Tutti i token della stessa
sessione condividono `session_id` e la scadenza assoluta della sessione. Un token già usato
che viene ripresentato è stato copiato: l'IAM chiude l'intera sessione.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "002_refresh_tokens"
down_revision: Union[str, None] = "001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("session_id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("access_jti", sa.String(length=64), nullable=False),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)
    op.create_index("ix_refresh_tokens_session_id", "refresh_tokens", ["session_id"])
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(sa.text("REVOKE ALL ON refresh_tokens FROM PUBLIC;"))
    for role_name, statements in (
        # Solo lo IAM gestisce le sessioni.
        ("saas_iam", [
            "GRANT SELECT, INSERT, UPDATE, DELETE ON refresh_tokens TO saas_iam;",
            "GRANT USAGE, SELECT ON SEQUENCE refresh_tokens_id_seq TO saas_iam;",
        ]),
        # Il worker toglie le sessioni scadute, come già fa con i token revocati.
        ("saas_worker", ["GRANT SELECT (id, expires_at), DELETE ON refresh_tokens TO saas_worker;"]),
    ):
        if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role_name}).first():
            for stmt in statements:
                op.execute(sa.text(stmt))


def downgrade() -> None:
    op.drop_table("refresh_tokens")
