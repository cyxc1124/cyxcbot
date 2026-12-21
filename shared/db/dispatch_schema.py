"""Frozen schema of revision 6cf18ad7e0f9 for upgrade and empty-stamp repair."""

import sqlalchemy as sa

from shared.db.deadline_schema import has_auto_deadline

JOB = "shared_db_pushdispatchjob"
ATTEMPT = "shared_db_pushattempt"
DECISION = "shared_db_pushdecision"


_metadata = sa.MetaData()
# 仅供外键解析，不创建或修改上游表。
for parent in ("shared_db_pushbatch", "shared_db_pushqueuetarget"):
    sa.Table(parent, _metadata, sa.Column("id", sa.Integer(), primary_key=True))

_job = sa.Table(
    JOB,
    _metadata,
    sa.Column(
        "batch_id",
        sa.Integer(),
        sa.ForeignKey("shared_db_pushbatch.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    sa.Column("run_id", sa.String(64), nullable=False),
    sa.Column("phase", sa.String(16), nullable=False, server_default="ready"),
    sa.Column("owner_id", sa.String(64)),
    sa.Column("claim_token", sa.String(64)),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column(
        "auto_rate_limit_enabled",
        sa.Boolean(),
        nullable=False,
        server_default=sa.false(),
    ),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Index("ix_pushdispatchjob_phase_run_batch", "phase", "run_id", "batch_id"),
    sa.Index("ix_pushdispatchjob_phase_expires", "phase", "expires_at"),
)
_attempt = sa.Table(
    ATTEMPT,
    _metadata,
    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
    sa.Column(
        "target_pk",
        sa.Integer(),
        sa.ForeignKey("shared_db_pushqueuetarget.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("batch_id", sa.Integer(), nullable=False),
    sa.Column("claim_token", sa.String(64)),
    sa.Column("part_key", sa.String(128), nullable=False),
    sa.Column("status", sa.String(24), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Index("ix_pushattempt_target_part_id", "target_pk", "part_key", "id"),
    sa.Index("ix_pushattempt_batch_status", "batch_id", "status"),
    sqlite_autoincrement=True,
)
DECISIONS = sa.Table(
    DECISION,
    _metadata,
    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
    sa.Column("event_key", sa.String(255), nullable=False),
    sa.Column("target_key", sa.String(160), nullable=False),
    sa.Column(
        "subscription_id",
        sa.String(32),
        nullable=False,
        server_default=sa.text("''"),
    ),
    sa.Column("decision", sa.String(24), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint(
        "event_key",
        "target_key",
        "subscription_id",
        "decision",
        name="uq_pushdecision_event_target_subscription_decision",
    ),
    sqlite_autoincrement=True,
)

_TABLES = (_job, _attempt, DECISIONS)


def _expected_default(column: sa.Column, dialect) -> str | None:
    if column.server_default is None:
        return None
    value = column.server_default.arg
    if isinstance(value, str):
        value = sa.literal(value)
    return str(value.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def _matches_columns(inspector: sa.Inspector, table: sa.Table) -> bool:
    dialect = inspector.dialect
    columns = {col["name"]: col for col in inspector.get_columns(table.name)}
    if table.name == JOB and has_auto_deadline(inspector):
        del columns["auto_deadline_at"]
    if columns.keys() != set(table.c.keys()):
        return False
    for expected in table.c:
        col = columns[expected.name]
        if (
            col["type"].compile(dialect=dialect)
            != expected.type.compile(dialect=dialect)
            or col["nullable"] != expected.nullable
            or col.get("computed")
            or col.get("identity")
        ):
            return False
        default = col["default"]
        if dialect.name == "postgresql":
            if expected.name == "id":
                if default != f"nextval('{table.name}_id_seq'::regclass)":
                    return False
                continue
            if default:
                default = default.removesuffix("::character varying")
        if default != _expected_default(expected, dialect):
            return False
    if dialect.name == "sqlite" and "id" in columns:
        ddl = inspector.bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:name"),
            {"name": table.name},
        ).scalar_one()
        if "AUTOINCREMENT" not in ddl.upper():
            return False
    return True


def _matches_constraints(inspector: sa.Inspector, table: sa.Table) -> bool:
    name = table.name
    return (
        inspector.get_pk_constraint(name)["constrained_columns"]
        == table.primary_key.columns.keys()
        and not inspector.get_check_constraints(name)
        and [u["column_names"] for u in inspector.get_unique_constraints(name)]
        == [
            c.columns.keys()
            for c in table.constraints
            if isinstance(c, sa.UniqueConstraint)
        ]
        and [
            (
                fk["constrained_columns"],
                fk["referred_schema"],
                fk["referred_table"],
                fk["referred_columns"],
                fk["options"],
            )
            for fk in inspector.get_foreign_keys(name)
        ]
        == [
            (
                [fk.parent.name],
                None,
                fk.column.table.name,
                [fk.column.name],
                {"ondelete": fk.ondelete},
            )
            for fk in table.foreign_keys
        ]
    )


def pending_dispatch_ddl(inspector: sa.Inspector) -> list[sa.Table | sa.Index]:
    """Validate all surviving objects before issuing any non-transactional DDL."""
    pending = []
    for table in _TABLES:
        if not inspector.has_table(table.name):
            # Table.create() 同时建索引；已有表只补中断时未建的索引。
            pending.append(table)
            continue
        if not _matches_columns(inspector, table) or not _matches_constraints(
            inspector, table
        ):
            raise RuntimeError(
                f"{table.name} 现有结构与迁移 6cf18ad7e0f9 不符，请核对数据库结构"
            )
        actual = {
            i["name"]: i
            for i in inspector.get_indexes(table.name)
            if not i.get("duplicates_constraint")
        }
        for index in table.indexes:
            if index.name not in actual:
                pending.append(index)
                continue
            existing = actual[index.name]
            if (
                existing["column_names"] != index.columns.keys()
                or existing.get("column_sorting")
                or existing.get("dialect_options", {}).get(
                    f"{inspector.dialect.name}_where"
                )
                is not None
            ):
                raise RuntimeError(f"{index.name} 现有结构与迁移 6cf18ad7e0f9 不符")
        if any(i["unique"] for i in actual.values()):
            raise RuntimeError(f"{table.name} 存在迁移 6cf18ad7e0f9 之外的唯一索引")
    return pending
