"""Column shared by revision 3e7d01b5ac92 and empty-stamp repair."""

from sqlalchemy import Boolean, Inspector


def has_plan_failure(inspector: Inspector) -> bool:
    table = "shared_db_pushplantarget"
    if not inspector.has_table(table):
        return False
    for column in inspector.get_columns(table):
        if column["name"] != "failure_recorded":
            continue
        if (
            not isinstance(column["type"], Boolean)
            or column.get("primary_key")
            or not column["nullable"]
            or column["default"] is not None
            or column.get("computed") is not None
        ):
            raise RuntimeError(
                f"{table}.failure_recorded 列定义与迁移 3e7d01b5ac92 不符，请核对数据库结构"
            )
        return True
    return False
