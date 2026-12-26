"""Validate the nullable per-approval failure flags during upgrade and repair."""

from sqlalchemy import Boolean, Inspector


def has_plan_failure(inspector: Inspector) -> bool:
    return _has_flag(inspector, "failure_recorded", "3e7d01b5ac92")


def has_terminal_rejection(inspector: Inspector) -> bool:
    return _has_flag(inspector, "terminal_rejected", "16211a17a54e")


def _has_flag(inspector: Inspector, name: str, revision: str) -> bool:
    table = "shared_db_pushplantarget"
    if not inspector.has_table(table):
        return False
    for column in inspector.get_columns(table):
        if column["name"] != name:
            continue
        if (
            not isinstance(column["type"], Boolean)
            or column.get("primary_key")
            or not column["nullable"]
            or column["default"] is not None
            or column.get("computed") is not None
            or column.get("identity") is not None
        ):
            raise RuntimeError(
                f"{table}.{name} 列定义与迁移 {revision} 不符，请核对数据库结构"
            )
        return True
    return False
