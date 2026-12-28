"""Retain decisions for ignore and policy commands independently of queue cleanup."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.command_schema import has_push_command

revision = "7a941ec40f63"
down_revision = "73f05d0a29e4"
branch_labels = None
depends_on = None

_TABLE = "shared_db_pushcommand"


def upgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode() and has_push_command(sa.inspect(op.get_bind()))
    ):
        return
    op.create_table(
        _TABLE,
        sa.Column("command_key", sa.String(64), primary_key=True, nullable=False),
        sa.Column("request_signature", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_push_command(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_table(_TABLE)
