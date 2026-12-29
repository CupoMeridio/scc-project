"""Single-use refresh tokens for the sessions (15 minutes of access, session at most 8 hours).

Each row is a refresh token, stored only as a SHA-256 hash. All tokens of the same
session share `session_id` and the absolute expiry of the session. An already used token
that is presented again has been copied: the IAM closes the whole session.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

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
        # Only the IAM manages sessions.
        ("saas_iam", [
            "GRANT SELECT, INSERT, UPDATE, DELETE ON refresh_tokens TO saas_iam;",
            "GRANT USAGE, SELECT ON SEQUENCE refresh_tokens_id_seq TO saas_iam;",
        ]),
        # The worker removes expired sessions, as it does with revoked tokens.
        ("saas_worker", ["GRANT SELECT (id, expires_at), DELETE ON refresh_tokens TO saas_worker;"]),
    ):
        if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role_name}).first():
            for stmt in statements:
                op.execute(sa.text(stmt))


def downgrade() -> None:
    op.drop_table("refresh_tokens")
