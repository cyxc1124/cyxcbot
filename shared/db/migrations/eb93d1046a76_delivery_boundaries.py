"""Preserve subscription starts, pin lineage and per-recipient delivery clocks."""

import sqlalchemy as sa
from alembic import op

revision = "eb93d1046a76"
down_revision = "ce792d32b461"
branch_labels = None
depends_on = None

STATE = "shared_db_pushsubscriptionstate"
DYNAMIC = "shared_db_dynamicmonitorstate"
CLOCK = "shared_db_pushtargetclock"


def _normalize_members(db) -> None:
    state = sa.table(
        STATE,
        sa.column("source_plugin"),
        sa.column("source_key"),
        sa.column("members", sa.JSON()),
    )
    for plugin, source, members in db.execute(sa.select(state)):
        if not members:
            continue
        normalized = {}
        # An existing canonical identity wins over an alias of the same recipient.
        for key, value in members.items():
            kind, _, number = key.partition(":")
            wire = f"{kind}:{int(number)}" if number.isdecimal() else key
            normalized[wire] = members.get(wire, value)
        if normalized != members:
            db.execute(
                state.update()
                .where(state.c.source_plugin == plugin, state.c.source_key == source)
                .values(members=normalized)
            )


def _normalize_pending(db) -> None:
    target = sa.table(
        "shared_db_pushqueuetarget",
        *(
            sa.column(k)
            for k in (
                "id",
                "item_id",
                "channel",
                "target_type",
                "target_id",
                "status",
                "part_progress",
                "in_flight_part",
                "last_error",
            )
        ),
    )
    item = sa.table(
        "shared_db_pushqueueitem",
        *(sa.column(k) for k in ("id", "version", "status", "resolved_at")),
    )
    t, i = target.c, item.c
    active = ("pending", "failed", "uncertain")
    # Do not delete historical rows or invalidate immutable plan references.
    aliases = (
        sa.select(target)
        .join(item, i.id == t.item_id)
        .where(
            i.status.in_(("pending", "queued", "sending")),
            t.channel == "onebot",
            t.target_id.like("0%"),
        )
        .order_by(t.id)
    )
    for row in db.execute(aliases):
        if not row.target_id.isdecimal():
            continue
        wire = str(int(row.target_id))
        if wire == row.target_id:
            continue
        other = db.execute(
            sa.select(target).where(
                t.item_id == row.item_id,
                t.target_type == row.target_type,
                t.target_id == wire,
            )
        ).first()
        if other is None:
            db.execute(target.update().where(t.id == row.id).values(target_id=wire))
        else:
            if row.status in active:
                db.execute(
                    target.update()
                    .where(t.id == row.id)
                    .values(status="skipped", last_error="同一接收目标的重复编号已合并")
                )
            if other.status in active:
                if row.status == "sent":
                    db.execute(
                        target.update()
                        .where(t.id == other.id)
                        .values(status="skipped", last_error="同一接收目标已有成功回执")
                    )
                elif (
                    row.status == "uncertain"
                    or row.in_flight_part is not None
                    or row.part_progress
                ):
                    db.execute(
                        target.update()
                        .where(t.id == other.id)
                        .values(
                            status="uncertain",
                            last_error="旧编号有在途请求或分段进度，请先核实",
                        )
                    )
        db.execute(
            item.update().where(i.id == row.item_id).values(version=i.version + 1)
        )
        if other is not None:
            db.execute(
                item.update()
                .where(
                    i.id == row.item_id,
                    i.status == "pending",
                    ~sa.exists(
                        sa.select(t.id).where(
                            t.item_id == row.item_id, t.status.in_(active)
                        )
                    ),
                )
                .values(status="completed", resolved_at=sa.func.now())
            )


def upgrade(name: str = "") -> None:
    if name:
        return
    op.add_column(STATE, sa.Column("joined_at", sa.JSON(none_as_null=True)))
    op.add_column(DYNAMIC, sa.Column("pin_origins", sa.JSON(none_as_null=True)))
    db = op.get_bind()
    _normalize_members(db)
    _normalize_pending(db)
    op.create_table(
        CLOCK,
        sa.Column("channel", sa.String(32), primary_key=True),
        sa.Column("target_type", sa.String(16), primary_key=True),
        sa.Column("target_id", sa.String(128), primary_key=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("manual_deadline", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table(CLOCK)
    op.drop_column(DYNAMIC, "pin_origins")
    op.drop_column(STATE, "joined_at")
