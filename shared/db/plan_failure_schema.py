"""Validate the nullable per-approval failure flags during upgrade and repair."""

import re
from contextlib import nullcontext

from sqlalchemy import Boolean, Engine, Inspector

_TABLE = "shared_db_pushplantarget"


def has_plan_failure(inspector: Inspector) -> bool:
    return _has_flag(inspector, "failure_recorded", "3e7d01b5ac92")


def has_terminal_rejection(inspector: Inspector) -> bool:
    return _has_flag(inspector, "terminal_rejected", "16211a17a54e")


def _flag_values(
    inspector: Inspector, name: str, expression: str, *, check: bool
) -> set[bool | None]:
    # 只对单列布尔表达式求真值，不执行自定义函数、子查询或依赖其他列的表达式。
    if not re.fullmatch(
        rf'(?:[\s(),0-9<>=!]|(?:"{name}"|`{name}`|\[{name}\]|\b{name}\b)(?!\s*\()|'
        r"\b(?:null|true|false|is|not|and|or|in|between|distinct|from)\b)+",
        expression,
        re.IGNORECASE | re.ASCII,
    ):
        return set()
    # CHECK 仅在结果为假时拒绝，部分唯一索引仅收录结果为真的行。
    bind = inspector.bind
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as db:
        return set(
            db.exec_driver_sql(
                f"SELECT {name} FROM (SELECT TRUE AS {name} UNION ALL SELECT FALSE "
                f"UNION ALL SELECT NULL) flags WHERE ({expression}) IS "
                f"{'FALSE' if check else 'TRUE'}"
            ).scalars()
        )


def _restricts_flag(inspector: Inspector, name: str) -> bool:
    for check in inspector.get_check_constraints(_TABLE):
        expression = check["sqltext"]
        if name in expression.lower() and _flag_values(
            inspector, name, expression, check=True
        ):
            return True

    # SQLite 的列内 UNIQUE 由自动索引实现。含完整计划主键的索引不会额外限制标记。
    for index in inspector.get_indexes(_TABLE, include_auto_indexes=True):
        keys = set(index["column_names"])
        if not index["unique"] or {"batch_id", "target_pk"} <= keys:
            continue
        options = index.get("dialect_options", {})
        predicate = options.get(f"{inspector.dialect.name}_where")
        if predicate is None:
            if name in keys:
                return True
            continue
        if name not in keys and name not in str(predicate).lower():
            continue
        values = _flag_values(inspector, name, str(predicate), check=False)
        # 标记只出现在 WHERE 时，即使标记为 NULL，实际的索引键也可能重复。
        if name in keys and not options.get("postgresql_nulls_not_distinct"):
            values.discard(None)
        if values:
            return True
    return False


def _has_flag(inspector: Inspector, name: str, revision: str) -> bool:
    if not inspector.has_table(_TABLE):
        return False
    for column in inspector.get_columns(_TABLE):
        if column["name"] != name:
            continue
        if (
            not isinstance(column["type"], Boolean)
            or column.get("primary_key")
            or not column["nullable"]
            or column["default"] is not None
            or column.get("computed") is not None
            or column.get("identity") is not None
            or _restricts_flag(inspector, name)
        ):
            raise RuntimeError(
                f"{_TABLE}.{name} 列定义或约束与迁移 {revision} 不符，请核对数据库结构"
            )
        return True
    return False
