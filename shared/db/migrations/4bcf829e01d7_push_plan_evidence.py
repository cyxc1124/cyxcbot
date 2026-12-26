"""Keep stop intent and failure evidence per approval and count each execution once."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.command_schema import has_push_command
from shared.db.deadline_schema import has_auto_deadline
from shared.db.dispatch_schema import pending_dispatch_ddl
from shared.db.plan_evidence_schema import (
    EVIDENCE_COLUMNS,
    EXECUTION_INDEX,
    RECORD,
    evidence_schema,
)
from shared.db.plan_failure_schema import has_plan_failure

revision = "4bcf829e01d7"
down_revision = "3e7d01b5ac92"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    present, indexed = set(), False
    if not context.is_offline_mode():
        inspector = sa.inspect(op.get_bind())
        # 草稿库带有版本号，须确认原迁移结构，不能仅凭版本号接入。
        if (
            pending_dispatch_ddl(inspector)
            or not has_auto_deadline(inspector)
            or not has_push_command(inspector)
            or not has_plan_failure(inspector)
            or not inspector.has_table(RECORD)
        ):
            raise RuntimeError("迁移 3e7d01b5ac92 前置结构不完整，请核对数据库")
        # SQLite 可能仅提交了部分加列操作。先核对全部已有列，再补缺失项。
        present, indexed = evidence_schema(inspector)
    for (table, column), datatype in EVIDENCE_COLUMNS.items():
        if (table, column) not in present:
            op.add_column(table, sa.Column(column, datatype, nullable=True))
    if not indexed:
        op.create_index(EXECUTION_INDEX, RECORD, ["execution_key"], unique=True)


def downgrade(name: str = "") -> None:
    if name:
        return
    present, indexed = set(EVIDENCE_COLUMNS), True
    if not context.is_offline_mode():
        present, indexed = evidence_schema(sa.inspect(op.get_bind()))
    if indexed:
        op.drop_index(EXECUTION_INDEX, table_name=RECORD)
    for table, column in reversed(EVIDENCE_COLUMNS):
        if (table, column) in present:
            op.drop_column(table, column)
