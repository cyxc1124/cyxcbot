"""Validate the delivery history lookup index for revision 718c49e6f23d."""

from contextlib import nullcontext

import sqlalchemy as sa

from shared.db.plan_evidence_schema import RECORD

HISTORY_INDEX = "ix_pushdeliveryrecord_item_batch"
HISTORY_COLUMNS = ["queue_item_id", "batch_id"]


def _usable_index(inspector: sa.Inspector) -> bool:
    dialect = inspector.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        return True
    bind = inspector.bind
    params = {"table_name": RECORD, "index_name": HISTORY_INDEX}
    with bind.connect() if isinstance(bind, sa.Engine) else nullcontext(bind) as db:
        if dialect == "sqlite":
            # 反射依赖解析建索引语句，可能漏掉紧接右括号的 WHERE。
            partial = db.scalar(
                sa.text(
                    "SELECT partial FROM pragma_index_list(:table_name) "
                    "WHERE name = :index_name"
                ),
                params,
            )
            return partial == 0
        # 旧版反射可能没有 invalid 标记，且不暴露并发建索引时的就绪状态。
        state = db.execute(
            sa.text(
                "SELECT i.indisvalid, i.indisready FROM pg_catalog.pg_index AS i "
                "JOIN pg_catalog.pg_class AS c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = pg_catalog.to_regclass(:table_name) "
                "AND c.relname = :index_name"
            ),
            params,
        ).one_or_none()
        return state == (True, True)


def has_queue_history_index(inspector: sa.Inspector) -> bool:
    for index in inspector.get_indexes(RECORD):
        if index["name"] != HISTORY_INDEX:
            continue
        options = index.get("dialect_options", {})
        if (
            index["unique"]
            or index["column_names"] != HISTORY_COLUMNS
            or options.get(f"{inspector.dialect.name}_where") is not None
            or options.get("postgresql_using", "btree") != "btree"
            or options.get("postgresql_invalid")
            or not _usable_index(inspector)
        ):
            raise RuntimeError(
                f"{HISTORY_INDEX} 定义与迁移 718c49e6f23d 不符或尚不可用，请核对索引结构和状态"
            )
        return True
    return False
