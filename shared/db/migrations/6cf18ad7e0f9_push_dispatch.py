"""Persist dispatch ownership, per-part attempts and durable push decisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

revision = "6cf18ad7e0f9"
down_revision = "c8b41d3a070e"
branch_labels = None
depends_on = None

JOB = "shared_db_pushdispatchjob"
ATTEMPT = "shared_db_pushattempt"
DECISION = "shared_db_pushdecision"


def _event_key(row) -> str | None:
    source, event = row.source_key.strip(), row.event_id.strip()
    if not source or not event:
        return None
    match row.platform, row.source_plugin, row.event_type:
        case "bilibili", "dynamic_monitor", "dynamic" | "video":
            return f"bilibili:dynamic:{source}:{event}"
        case "bilibili", "dynamic_monitor", "pinned":
            return f"bilibili:pinned:{source}:{event}"
        case "x", "x_monitor", "tweet":
            return f"x:tweet:{source}:{event}"
        case "bilibili", "live_monitor", "live_start" | "live_end":
            return _live_event_key(row.event_type, source, event)
        case _:
            return None


def _live_event_key(kind: str, source: str, event: str) -> str | None:
    # Keep the original subscription owner. Only normalize the room prefix
    # of a session belonging to that room, leaving any remaining colons intact.
    if not source.isascii() or not source.isdecimal():
        return None
    room = source.lstrip("0")
    if not room:
        return None
    prefix, sep, suffix = event.partition(":")
    if sep and prefix.lstrip("0") == room:
        event = f"{room}:{suffix}"
    return f"bilibili:{kind}:{source}:{event}"


def _restore_decisions(db, decisions):
    # A detached audit proves a whole-event ignore, but carries neither
    # a subscription identity nor the round of a repeated pin.
    query = sa.text("""
        SELECT i.platform, i.source_plugin, i.event_type, i.source_key, i.event_id,
               i.status AS item_status,
               t.status AS target_status, t.target_type, t.target_id, t.subscription_id,
               CASE WHEN i.event_type <> 'pinned' AND i.event_time_reliable
                         AND i.event_time < i.observed_at
                    THEN i.event_time ELSE i.observed_at END AS cutoff
        FROM shared_db_pushqueueitem i
        LEFT JOIN shared_db_pushqueuetarget t
          ON t.item_id = i.id AND t.status IN ('sent', 'skipped')
        WHERE i.dedupe_key NOT LIKE 'archived:%'
          AND (i.status = 'ignored' OR t.id IS NOT NULL)
        UNION ALL
        SELECT r.platform, r.source_plugin, r.event_type, r.source_key, r.event_id, 'ignored',
               NULL, NULL, NULL, NULL, r.created_at
        FROM shared_db_pushdeliveryrecord r
        WHERE r.event_type <> 'pinned'
          AND r.action = 'ignore' AND r.outcome = 'ignored'
          AND NOT EXISTS (
              SELECT 1 FROM shared_db_pushqueueitem i WHERE i.id = r.queue_item_id
          )
        ORDER BY cutoff
    """).columns(cutoff=sa.DateTime(timezone=True))
    insert = sqlite_insert if db.dialect.name == "sqlite" else pg_insert
    stmt = insert(decisions).on_conflict_do_nothing(
        index_elements=["event_key", "target_key", "subscription_id", "decision"]
    )
    for page in db.execute(query).partitions(160):
        entries = {}
        for row in page:
            key = _event_key(row)
            if not key:
                continue
            if row.item_status == "ignored":
                entries.setdefault((key, "*", "", "ignored"), row.cutoff)
            if row.target_status:
                name = row.target_id.strip()
                if name.isascii() and name.isdecimal():
                    name = name.lstrip("0") or "0"
                elif name.isdecimal() and len(name) <= 128:
                    name = str(int(name))
                target = f"{row.target_type}:{name}"
                decision = "sent" if row.target_status == "sent" else "ignored"
                entries.setdefault(
                    (key, target, row.subscription_id, decision), row.cutoff
                )
        if entries:
            db.execute(
                stmt,
                [
                    dict(
                        event_key=key,
                        target_key=target,
                        subscription_id=identity,
                        decision=decision,
                        created_at=at,
                    )
                    for (key, target, identity, decision), at in entries.items()
                ],
            )


def upgrade(name: str = "") -> None:
    if name:
        return
    # 旧批次只允许恢复和结算，不能在升级时补发执行权。
    op.create_table(
        JOB,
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
    )
    op.create_index(
        "ix_pushdispatchjob_phase_run_batch", JOB, ["phase", "run_id", "batch_id"]
    )
    op.create_index("ix_pushdispatchjob_phase_expires", JOB, ["phase", "expires_at"])
    op.create_table(
        ATTEMPT,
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
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_pushattempt_target_part_id", ATTEMPT, ["target_pk", "part_key", "id"]
    )
    op.create_index("ix_pushattempt_batch_status", ATTEMPT, ["batch_id", "status"])
    decisions = op.create_table(
        DECISION,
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
    _restore_decisions(op.get_bind(), decisions)


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table(DECISION)
    op.drop_table(ATTEMPT)
    op.drop_table(JOB)
