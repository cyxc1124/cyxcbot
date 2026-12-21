"""Schema contract shared by revision 73f05d0a29e4 and startup repair."""

from sqlalchemy import DATETIME, DateTime, Inspector


def has_auto_deadline(inspector: Inspector) -> bool:
    table = "shared_db_pushdispatchjob"
    for column in inspector.get_columns(table):
        if column["name"] != "auto_deadline_at":
            continue
        datatype = column["type"]
        # SQLite 不保存时区标记；PostgreSQL 必须能无损保存 UTC 截止时间。
        if (
            not isinstance(datatype, DateTime)
            or (
                inspector.dialect.name == "sqlite"
                and not isinstance(datatype, DATETIME)
            )
            or (inspector.dialect.name == "postgresql" and not datatype.timezone)
            or getattr(datatype, "precision", None) not in (None, 6)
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
