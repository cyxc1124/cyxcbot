"""Persist approved recipients, connection epochs and in-flight segments."""

import sqlalchemy as sa
from alembic import op

revision = "81bb625ba103"
down_revision = "f2g3h4i5j6k7"
branch_labels = None
depends_on = None

CHANNEL = "shared_db_pushchannelstate"
BATCH = "shared_db_pushbatch"
TARGET = "shared_db_pushqueuetarget"
PLAN = "shared_db_pushplantarget"


def upgrade(name: str = "") -> None:
    if name:
        return
    op.add_column(
        CHANNEL, sa.Column("epoch", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        BATCH,
        sa.Column(
            "trigger_mode", sa.String(16), nullable=False, server_default="manual"
        ),
    )
    op.add_column(BATCH, sa.Column("command_key", sa.String(64)))
    op.add_column(BATCH, sa.Column("request_signature", sa.String(64)))
    op.add_column(BATCH, sa.Column("result_json", sa.Text()))
    op.create_index(
        "ix_shared_db_pushbatch_command_key", BATCH, ["command_key"], unique=True
    )
    op.add_column(TARGET, sa.Column("owner_batch_id", sa.Integer()))
    op.add_column(TARGET, sa.Column("in_flight_part", sa.Integer()))
    op.create_index(
        "ix_shared_db_pushqueuetarget_owner_batch_id", TARGET, ["owner_batch_id"]
    )
    op.create_table(
        PLAN,
        sa.Column(
            "batch_id",
            sa.Integer(),
            sa.ForeignKey(BATCH + ".id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "target_pk",
            sa.Integer(),
            sa.ForeignKey(TARGET + ".id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("start_part", sa.Integer(), nullable=False),
        sa.Column("approved_version", sa.Integer(), nullable=False),
        sa.Column("plan_fingerprint", sa.String(128), nullable=False),
    )
    op.create_index("ix_shared_db_pushplantarget_target_pk", PLAN, ["target_pk"])


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table(PLAN)
    op.drop_index("ix_shared_db_pushqueuetarget_owner_batch_id", table_name=TARGET)
    op.drop_index("ix_shared_db_pushbatch_command_key", table_name=BATCH)
    for table, columns in [
        (TARGET, ("in_flight_part", "owner_batch_id")),
        (BATCH, ("command_key", "request_signature", "result_json", "trigger_mode")),
        (CHANNEL, ("epoch",)),
    ]:
        for column in columns:
            op.drop_column(table, column)
