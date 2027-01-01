"""Look up batch history by queue item during terminal item cleanup."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.plan_evidence_schema import RECORD
from shared.db.queue_history_schema import (
    HISTORY_COLUMNS,
    HISTORY_INDEX,
    has_queue_history_index,
)

revision = "718c49e6f23d"
down_revision = "ab239f12c805"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and has_queue_history_index(sa.inspect(op.get_bind()))
    ):
        return
    op.create_index(HISTORY_INDEX, RECORD, HISTORY_COLUMNS)


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_queue_history_index(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_index(HISTORY_INDEX, table_name=RECORD)
