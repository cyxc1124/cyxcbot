"""Schema contract shared by revision 73f05d0a29e4 and startup repair."""

from sqlalchemy import DATETIME, DateTime, Inspector


def is_utc_datetime(inspector: Inspector, datatype: object) -> bool:
    # SQLite 不保存时区标记；PostgreSQL 必须能无损保存带微秒的 UTC 时间。
    return (
        isinstance(datatype, DateTime)
        and (inspector.dialect.name != "sqlite" or isinstance(datatype, DATETIME))
        and (inspector.dialect.name != "postgresql" or datatype.timezone)
        and getattr(datatype, "precision", None) in (None, 6)
    )


def has_auto_deadline(inspector: Inspector) -> bool:
    table = "shared_db_pushdispatchjob"
    for column in inspector.get_columns(table):
        if column["name"] != "auto_deadline_at":
            continue
        if (
            not is_utc_datetime(inspector, column["type"])
            or column.get("primary_key")
            or not column["nullable"]
            or column["default"] is not None
            or column.get("computed") is not None
        ):
            raise RuntimeError(
                f"{table}.auto_deadline_at 列定义与迁移 73f05d0a29e4 不符，请核对数据库结构"
            )
        return True
    return False
