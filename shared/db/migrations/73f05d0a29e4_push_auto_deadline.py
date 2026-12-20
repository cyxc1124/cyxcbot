"""Preserve the original publication deadline of automatic push plans."""

import sqlalchemy as sa
from alembic import op

revision = "73f05d0a29e4"
down_revision = "6cf18ad7e0f9"
branch_labels = None
depends_on = None

_TABLE = "shared_db_pushdispatchjob"


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column("auto_deadline_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column(_TABLE, "auto_deadline_at")
