"""Misure dell'SLA monitor.

Ogni controllo del monitor è una riga: tipo (previsione attraverso il gateway, campione del
dispositivo simulato, stato dell'ultimo controllo di qualità del Champion), esito, codice
HTTP e tempo di risposta. Il ruolo saas_sla può solo inserire; il manager le legge per la
dashboard; il job di retention cancella le misure oltre il periodo di conservazione.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "007_sla_measures"
down_revision: Union[str, None] = "006_training_forecasts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sla_measures",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("detail", sa.String(length=200), nullable=True),
    )
    op.create_index("ix_sla_measures_kind_measured_at", "sla_measures", ["kind", "measured_at"])

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(sa.text("REVOKE ALL ON sla_measures FROM PUBLIC;"))
    for role_name, statements in (
        ("saas_sla", [
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_sla;",
            "GRANT INSERT ON sla_measures TO saas_sla;",
            "GRANT USAGE ON SEQUENCE sla_measures_id_seq TO saas_sla;",
        ]),
        ("saas_manager", ["GRANT SELECT ON sla_measures TO saas_manager;"]),
        ("saas_retention", ["GRANT SELECT (id, measured_at), DELETE ON sla_measures TO saas_retention;"]),
    ):
        if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role_name}).first():
            for stmt in statements:
                op.execute(sa.text(stmt))


def downgrade() -> None:
    op.drop_table("sla_measures")
