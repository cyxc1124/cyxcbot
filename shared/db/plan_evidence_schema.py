"""Validate existing plan evidence before resuming revision 4bcf829e01d7."""

import sqlalchemy as sa

from shared.db.deadline_schema import is_utc_datetime

PLAN = "shared_db_pushplantarget"
RECORD = "shared_db_pushdeliveryrecord"
EXECUTION_INDEX = "uq_pushdeliveryrecord_execution_key"
EVIDENCE_COLUMNS = {
    (PLAN, "stop_reason"): sa.String(64),
    (PLAN, "stopped_at"): sa.DateTime(timezone=True),
    (PLAN, "failure_reason"): sa.Text(),
    (RECORD, "execution_key"): sa.String(64),
}


def evidence_schema(inspector: sa.Inspector) -> tuple[set[tuple[str, str]], bool]:
    present = set()
    for table in (PLAN, RECORD):
        if not inspector.has_table(table):
            continue
        for column in inspector.get_columns(table):
            name, datatype = column["name"], column["type"]
            expected = EVIDENCE_COLUMNS.get((table, name))
            if expected is None:
                continue
            valid_type = (
                is_utc_datetime(inspector, datatype)
                if isinstance(expected, sa.DateTime)
                else datatype.compile(dialect=inspector.dialect)
                == expected.compile(dialect=inspector.dialect)
            )
            if (
                not valid_type
                or not column["nullable"]
                or column["default"] is not None
                or column.get("primary_key")
                or column.get("computed") is not None
                or column.get("identity") is not None
            ):
                raise RuntimeError(
                    f"{table}.{name} 列定义与迁移 4bcf829e01d7 不符，请核对数据库结构"
                )
            present.add((table, name))

    if inspector.has_table(RECORD):
        for index in inspector.get_indexes(RECORD):
            if index["name"] != EXECUTION_INDEX:
                continue
            options = index.get("dialect_options", {})
            if (
                not index["unique"]
                or index["column_names"] != ["execution_key"]
                or options.get(f"{inspector.dialect.name}_where") is not None
                or options.get("postgresql_nulls_not_distinct")
            ):
                raise RuntimeError(f"{EXECUTION_INDEX} 定义与迁移 4bcf829e01d7 不符")
            return present, True
    return present, False
