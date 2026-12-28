"""Keep the terminal rejection decision independent of subscription status."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.command_schema import has_push_command
from shared.db.deadline_schema import has_auto_deadline
from shared.db.dispatch_schema import pending_dispatch_ddl
from shared.db.plan_evidence_schema import EVIDENCE_COLUMNS, PLAN, evidence_schema
from shared.db.plan_failure_schema import has_plan_failure, has_terminal_rejection

revision = "16211a17a54e"
down_revision = "4bcf829e01d7"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    if not context.is_offline_mode():
        inspector = sa.inspect(op.get_bind())
        present, indexed = evidence_schema(inspector)
        if (
            not indexed
            or present != set(EVIDENCE_COLUMNS)
            or pending_dispatch_ddl(inspector)
            or not has_auto_deadline(inspector)
            or not has_push_command(inspector)
            or not has_plan_failure(inspector)
        ):
            raise RuntimeError("迁移 4bcf829e01d7 前置结构不完整，请核对数据库")
        if has_terminal_rejection(inspector):
            return
    op.add_column(PLAN, sa.Column("terminal_rejected", sa.Boolean(), nullable=True))


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_terminal_rejection(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_column(PLAN, "terminal_rejected")
