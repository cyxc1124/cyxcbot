"""Frozen Rust redemption journal for migration ab239f12c805 and startup repair."""

import sqlalchemy as sa

from shared.db.command_schema import has_extra_unique
from shared.db.deadline_schema import is_utc_datetime

REDEMPTIONS = sa.Table(
    "shared_db_rustshopredemption",
    sa.MetaData(),
    sa.Column("bot_id", sa.String(32), primary_key=True),
    sa.Column("group_id", sa.String(32), primary_key=True),
    sa.Column("message_id", sa.String(32), primary_key=True),
    sa.Column("user_id", sa.String(32), nullable=False),
    sa.Column("steam_id", sa.String(20), nullable=False),
    sa.Column("binding_id", sa.Integer(), nullable=False),
    sa.Column("binding_alias", sa.String(32), nullable=False),
    sa.Column("item_id", sa.String(128), nullable=False),
    sa.Column("item_name", sa.String(128), nullable=False),
    sa.Column("quantity", sa.Integer(), nullable=False),
    sa.Column("total_cost", sa.Integer(), nullable=False),
    sa.Column("remaining_points", sa.Integer(), nullable=False),
    sa.Column("status", sa.String(16), nullable=False),
    sa.Column("reason", sa.String(128), nullable=False, server_default=""),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


def has_shop_redemption(inspector: sa.Inspector) -> bool:
    name = REDEMPTIONS.name
    if not inspector.has_table(name):
        return False
    columns = {col["name"]: col for col in inspector.get_columns(name)}
    if (
        columns.keys() != set(REDEMPTIONS.c.keys())
        or inspector.get_pk_constraint(name)["constrained_columns"]
        != REDEMPTIONS.primary_key.columns.keys()
        or inspector.get_foreign_keys(name)
        or inspector.get_check_constraints(name)
        or has_extra_unique(inspector, name)
    ):
        raise RuntimeError(f"{name} 现有结构与迁移不一致，无法继续")
    dialect = inspector.dialect
    for expected in REDEMPTIONS.c:
        col = columns[expected.name]
        default = col["default"]
        if default and dialect.name == "postgresql":
            default = default.removesuffix("::character varying")
        if (
            col["nullable"]
            or col.get("computed")
            or col.get("identity")
            or default != ("''" if expected.name == "reason" else None)
            or col["type"].compile(dialect=dialect)
            != expected.type.compile(dialect=dialect)
            or isinstance(expected.type, sa.DateTime)
            and not is_utc_datetime(inspector, col["type"])
        ):
            raise RuntimeError(f"{name}.{expected.name} 列定义与迁移不一致，无法继续")
    return True
