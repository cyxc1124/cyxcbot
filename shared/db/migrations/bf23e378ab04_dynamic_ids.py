"""Use signed 64-bit Bilibili cursor and pinned IDs."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.dynamic_id_schema import COLUMNS, TABLE, wide_dynamic_ids
from shared.db.plan_failure_schema import has_terminal_rejection

revision = "bf23e378ab04"
down_revision = "16211a17a54e"
branch_labels = None
depends_on = None


def _resize(*, widen: bool) -> None:
    bind = op.get_bind()
    if context.is_offline_mode():
        pending = COLUMNS.keys()
    else:
        inspector = sa.inspect(bind)
        if not has_terminal_rejection(inspector):
            raise RuntimeError("迁移 16211a17a54e 前置结构不完整，请核对数据库")
        wide = wide_dynamic_ids(inspector)
        pending = COLUMNS.keys() - wide if widen else wide
    if bind.dialect.name == "sqlite" or not pending:
        return
    if not widen and not context.is_offline_mode():
        table = sa.table(TABLE, *(sa.column(name) for name in COLUMNS))
        overflow = sa.or_(
            *(~table.c[name].between(-(2**31), 2**31 - 1) for name in pending)
        )
        if bind.scalar(sa.select(1).select_from(table).where(overflow).limit(1)):
            raise RuntimeError("动态或置顶编号超出 32 位范围，无法安全降级")
    for name, nullable in COLUMNS.items():
        if name in pending:
            op.alter_column(
                TABLE,
                name,
                existing_type=sa.Integer() if widen else sa.BigInteger(),
                type_=sa.BigInteger() if widen else sa.Integer(),
                existing_nullable=nullable,
            )


def upgrade(name: str = "") -> None:
    if not name:
        _resize(widen=True)


def downgrade(name: str = "") -> None:
    if not name:
        _resize(widen=False)
