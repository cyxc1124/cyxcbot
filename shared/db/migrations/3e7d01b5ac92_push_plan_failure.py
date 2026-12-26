"""Keep explicit target failures scoped to one push approval."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.plan_failure_schema import has_plan_failure

revision = "3e7d01b5ac92"
down_revision = "7a941ec40f63"
branch_labels = None
depends_on = None

_TABLE = "shared_db_pushplantarget"


def upgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode() and has_plan_failure(sa.inspect(op.get_bind()))
    ):
        return
    op.add_column(_TABLE, sa.Column("failure_recorded", sa.Boolean(), nullable=True))


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_plan_failure(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_column(_TABLE, "failure_recorded")
