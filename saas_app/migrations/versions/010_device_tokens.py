"""CGM devices authenticated by tokens signed by the IAM.

- devices no longer holds a key: a device proves its identity with a token signed by the IAM,
  which names the device and the patient and has a limited validity.
- saas_iam creates the devices, revokes them and reads them when a device renews its token.
- saas_worker reads the association between device and patient before storing a sample.
- saas_ingest loses every permission: the ingestion endpoint checks only the signature of the
  token and reaches neither the database nor the identity store. CloudNativePG then removes it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010_device_tokens"
down_revision: Union[str, None] = "009_patient_doctor_roles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

GRANTS = {
    "saas_iam": [
        "GRANT SELECT, INSERT, UPDATE (revoked_at) ON devices TO saas_iam;",
        "GRANT USAGE, SELECT ON SEQUENCE devices_id_seq TO saas_iam;",
    ],
    "saas_worker": [
        "GRANT SELECT (id, patient_id, revoked_at) ON devices TO saas_worker;",
    ],
}


def _role_exists(bind, name: str) -> bool:
    return bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": name}).first() is not None


def upgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.drop_index("ix_devices_key_hash")
        batch.drop_column("key_hash")

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for role, statements in GRANTS.items():
        if _role_exists(bind, role):
            for stmt in statements:
                op.execute(sa.text(stmt))
    if _role_exists(bind, "saas_ingest"):
        op.execute(sa.text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_ingest;"))
        op.execute(sa.text("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM saas_ingest;"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        if _role_exists(bind, "saas_iam"):
            op.execute(sa.text("REVOKE ALL ON devices FROM saas_iam;"))
            op.execute(sa.text("REVOKE ALL ON SEQUENCE devices_id_seq FROM saas_iam;"))
        if _role_exists(bind, "saas_worker"):
            op.execute(sa.text("REVOKE ALL ON devices FROM saas_worker;"))
    with op.batch_alter_table("devices") as batch:
        # Old devices get a placeholder hash that no key can match: they must be re-associated.
        batch.add_column(sa.Column("key_hash", sa.String(length=64), nullable=False,
                                   server_default="revoked-no-key"))
        batch.create_index("ix_devices_key_hash", ["key_hash"], unique=False)
