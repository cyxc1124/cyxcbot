"""Validate command storage before resuming an interrupted upgrade or startup repair."""

from contextlib import nullcontext

import sqlalchemy as sa

_TABLE = "shared_db_pushcommand"


def _has_extra_unique(inspector: sa.Inspector) -> bool:
    if inspector.dialect.name == "sqlite":
        # SQLite reflection can omit inline UNIQUE and expression indexes.
        bind = inspector.bind
        with bind.connect() if isinstance(bind, sa.Engine) else nullcontext(bind) as db:
            return any(
                row.unique and row.origin != "pk"
                for row in db.exec_driver_sql(f'PRAGMA index_list("{_TABLE}")')
            )
    return bool(inspector.get_unique_constraints(_TABLE)) or any(
        index["unique"] for index in inspector.get_indexes(_TABLE)
    )


def has_push_command(inspector: sa.Inspector) -> bool:
    # SQLite can commit the table DDL before Alembic writes the new revision.
    if not inspector.has_table(_TABLE):
        return False
    columns = {col["name"]: col for col in inspector.get_columns(_TABLE)}
    strings = ("command_key", "request_signature")
    if not (
        columns.keys() == {*strings, "result", "created_at"}
        and all(
            not col["nullable"]
            and col["default"] is None
            and col.get("computed") is None
            for col in columns.values()
        )
        and all(
            isinstance(columns[key]["type"], sa.VARCHAR)
            and columns[key]["type"].length == 64
            for key in strings
        )
        and isinstance(columns["result"]["type"], sa.JSON)
        and isinstance(columns["created_at"]["type"], sa.DateTime)
        and (
            inspector.dialect.name != "sqlite"
            or isinstance(columns["created_at"]["type"], sa.DATETIME)
        )
        and (
            inspector.dialect.name != "postgresql"
            or columns["created_at"]["type"].timezone
        )
        and inspector.get_pk_constraint(_TABLE)["constrained_columns"]
        == ["command_key"]
        and not _has_extra_unique(inspector)
    ):
        raise RuntimeError(f"{_TABLE} 现有结构与迁移不一致，无法继续")
    return True
