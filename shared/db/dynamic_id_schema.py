"""Dynamic IDs are signed 64-bit values. SQLite INTEGER already covers them."""

import sqlalchemy as sa

TABLE = "shared_db_dynamicmonitorstate"
COLUMNS = {"last_dynamic_id": False, "pinned_dynamic_id": True}


def wide_dynamic_ids(inspector: sa.Inspector) -> set[str]:
    columns = {col["name"]: col for col in inspector.get_columns(TABLE)}
    wide = set()
    for name, nullable in COLUMNS.items():
        col = columns.get(name)
        if (
            col is None
            or col["nullable"] != nullable
            or not isinstance(col["type"], sa.Integer)
            or isinstance(col["type"], sa.SmallInteger)
            or getattr(col["type"], "unsigned", False)
        ):
            raise RuntimeError(f"无法识别 {TABLE}.{name} 的整数类型或可空性")
        if inspector.bind.dialect.name == "sqlite" or isinstance(
            col["type"], sa.BigInteger
        ):
            wide.add(name)
    return wide
