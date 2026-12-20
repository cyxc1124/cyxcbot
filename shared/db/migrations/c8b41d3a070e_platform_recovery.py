"""Preserve batch classification and repair recipient aliases in historical snapshots."""

from collections import defaultdict
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "c8b41d3a070e"
down_revision = "f72a8c04db19"
branch_labels = None
depends_on = None

RECORD = "shared_db_pushdeliveryrecord"


def _repair_targets(db):
    """Keep primary keys and attach the wire ID to the successful receipt."""
    target = sa.table(
        "shared_db_pushqueuetarget",
        *(
            sa.column(k)
            for k in ("id", "item_id", "target_type", "target_id", "channel", "status")
        ),
    )
    t = target.c
    # The earlier repair could leave a leading-zero successful row next to
    # a skipped canonical row while a third recipient was still pending.
    query = (
        sa.select(target)
        .where(t.channel == "onebot", t.target_id.like("0%"))
        .order_by(t.id)
    )
    for row in db.execute(query):
        if not row.target_id.isdecimal():
            continue
        wire = str(int(row.target_id))
        if wire == row.target_id:
            continue
        other = db.execute(
            sa.select(t.id, t.status).where(
                t.item_id == row.item_id,
                t.target_type == row.target_type,
                t.target_id == wire,
            )
        ).first()
        if other is not None:
            if row.status != "sent" or other.status == "sent":
                continue
            db.execute(
                target.update()
                .where(t.id == other.id)
                .values(target_id=f"~alias-{other.id}")
            )
        db.execute(target.update().where(t.id == row.id).values(target_id=wire))
        if other is not None:
            # The alternate spelling must never become an executable duplicate.
            values = {"target_id": row.target_id}
            if other.status in ("pending", "failed", "uncertain"):
                values["status"] = "skipped"
            db.execute(target.update().where(t.id == other.id).values(**values))


def _repair_pin_keys(db):
    state = sa.table(
        "shared_db_dynamicmonitorstate",
        sa.column("uid"),
        sa.column("pin_origins", sa.JSON()),
    )
    for uid, origins in db.execute(
        sa.select(state).where(state.c.pin_origins.is_not(None))
    ):
        if not origins:
            continue
        fixed = {}
        for key, value in origins.items():
            kind, _, recipient = key.partition(":")
            canonical = f"{kind}:{int(recipient)}" if recipient.isdecimal() else key
            fixed[canonical] = origins.get(canonical, value)
        if fixed != origins:
            db.execute(
                state.update().where(state.c.uid == uid).values(pin_origins=fixed)
            )


def _align_live_starts(db):
    """Existing alias rows keep separate IDs but share continuous membership dates."""
    states = sa.table(
        "shared_db_pushsubscriptionstate",
        sa.column("source_plugin"),
        sa.column("source_key"),
        sa.column("members", sa.JSON()),
        sa.column("joined_at", sa.JSON()),
    )
    room = sa.table("shared_db_livetarget", sa.column("room_id"), sa.column("enabled"))
    groups = defaultdict(list)
    query = (
        sa.select(states)
        .join(room, room.c.room_id == states.c.source_key)
        .where(states.c.source_plugin == "live_monitor", room.c.enabled.is_(True))
    )
    for row in db.execute(query):
        key = row.source_key
        if row.members and key.isascii() and key.isdecimal() and int(key):
            groups[int(key)].append(row)
    for aliases in groups.values():
        if len(aliases) < 2:
            continue
        dates = defaultdict(list)
        for row in aliases:
            for name in row.members:
                dates[name].append((row.joined_at or {}).get(name))
        # A continuous legacy subscription with no lower bound stays continuous.
        first = {
            name: min(times, key=datetime.fromisoformat)
            for name, times in dates.items()
            if all(times)
        }
        for row in aliases:
            merged = {name: first[name] for name in row.members if name in first}
            if merged != (row.joined_at or {}):
                db.execute(
                    states.update()
                    .where(
                        states.c.source_plugin == "live_monitor",
                        states.c.source_key == row.source_key,
                    )
                    .values(joined_at=merged)
                )


def upgrade(name: str = "") -> None:
    if name:
        return
    db = op.get_bind()
    _repair_targets(db)
    _repair_pin_keys(db)
    _align_live_starts(db)
    # Null denotes an older audit where only the delivery result was stored.
    op.add_column(RECORD, sa.Column("counted_as_aborted", sa.Boolean(), nullable=True))


def downgrade(name: str = "") -> None:
    if not name:
        op.drop_column(RECORD, "counted_as_aborted")
