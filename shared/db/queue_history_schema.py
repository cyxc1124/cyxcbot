"""Validate the delivery history lookup index for revision 718c49e6f23d."""

import sqlalchemy as sa

from shared.db.plan_evidence_schema import RECORD

HISTORY_INDEX = "ix_pushdeliveryrecord_item_batch"
HISTORY_COLUMNS = ["queue_item_id", "batch_id"]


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
        ):
            raise RuntimeError(
                f"{HISTORY_INDEX} 定义与迁移 718c49e6f23d 不符，请核对数据库结构"
            )
        return True
    return False
