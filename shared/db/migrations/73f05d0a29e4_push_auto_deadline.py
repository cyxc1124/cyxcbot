"""Preserve the original publication deadline of automatic push plans."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.deadline_schema import has_auto_deadline

revision = "73f05d0a29e4"
down_revision = "6cf18ad7e0f9"
branch_labels = None
depends_on = None

_TABLE = "shared_db_pushdispatchjob"


def upgrade(name: str = "") -> None:
    # SQLite 可能已提交加列操作，但尚未更新 alembic_version。
    if name or (
        not context.is_offline_mode() and has_auto_deadline(sa.inspect(op.get_bind()))
    ):
        return
    op.add_column(
        _TABLE, sa.Column("auto_deadline_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_auto_deadline(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_column(_TABLE, "auto_deadline_at")
