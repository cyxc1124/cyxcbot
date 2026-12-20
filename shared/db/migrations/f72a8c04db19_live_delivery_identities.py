"""Carry terminal receipts and continuous subscription IDs across numeric aliases.

Data only. A database with an empty revision marker is inferred as eb93d1046a76
and can safely replay this repair.
"""

from collections import defaultdict

import sqlalchemy as sa
from alembic import op

revision = "f72a8c04db19"
down_revision = "eb93d1046a76"
branch_labels = None
depends_on = None


def _normalize_live_receipts(db):
    items = sa.table(
        "shared_db_pushqueueitem",
        sa.column("id"),
        sa.column("source_plugin"),
        sa.column("status"),
    )
    targets = sa.table(
        "shared_db_pushqueuetarget",
        *(
            sa.column(k)
            for k in ("id", "item_id", "channel", "target_type", "target_id", "status")
        ),
    )
    t, i = targets.c, items.c
    rows = (
        sa.select(targets)
        .join(items, i.id == t.item_id)
        .where(
            i.source_plugin == "live_monitor",
            i.status.in_(("completed", "expired", "ignored")),
            t.channel == "onebot",
            t.target_id.like("0%"),
        )
        .order_by(t.id)
    )
    for row in db.execute(rows):
        if not row.target_id.isdecimal():
            continue
        canonical = str(int(row.target_id))
        if canonical == row.target_id:
            continue
        other = db.execute(
            sa.select(t.id, t.status).where(
                t.item_id == row.item_id,
                t.target_type == row.target_type,
                t.target_id == canonical,
            )
        ).first()
        if other is not None:
            if other.status == "sent" or row.status != "sent":
                continue
            # Both rows describe the same wire ID. Preserve all row/plan IDs
            # and put the canonical spelling on the row carrying the receipt.
            db.execute(
                targets.update()
                .where(t.id == other.id)
                .values(target_id=f"~alias-{other.id}")
            )
        db.execute(targets.update().where(t.id == row.id).values(target_id=canonical))
        if other is not None:
            db.execute(
                targets.update().where(t.id == other.id).values(target_id=row.target_id)
            )


def _merge_live_members(db):
    live = sa.table(
        "shared_db_livetarget",
        sa.column("id"),
        sa.column("room_id"),
        sa.column("enabled"),
    )
    state = sa.table(
        "shared_db_pushsubscriptionstate",
        sa.column("source_plugin"),
        sa.column("source_key"),
        sa.column("members", sa.JSON()),
        sa.column("joined_at", sa.JSON()),
    )
    aliases = defaultdict(dict)
    for tid, key in db.execute(
        sa.select(live.c.id, live.c.room_id)
        .where(live.c.enabled.is_(True))
        .order_by(live.c.id)
    ):
        if key.isascii() and key.isdecimal() and int(key):
            aliases[int(key)][tid] = key
    for rooms in aliases.values():
        if len(rooms) < 2:
            continue
        scope = {}
        for kind in ("group", "user"):
            roster = sa.table(
                f"shared_db_livetarget{kind}",
                sa.column("live_target_id"),
                sa.column(f"{kind}_id"),
            )
            for owner, recipient in db.execute(
                sa.select(roster)
                .where(roster.c.live_target_id.in_(list(rooms)))
                .order_by(roster.c.live_target_id)
            ):
                value = str(int(recipient)) if recipient.isdecimal() else recipient
                scope.setdefault(f"{kind}:{value}", rooms[owner])
        source = state.c.source_plugin == "live_monitor"
        existing = {
            row.source_key: row
            for row in db.execute(
                sa.select(state).where(
                    source, state.c.source_key.in_(list(rooms.values()))
                )
            )
        }
        for room in rooms.values():
            row = existing.get(room)
            members = dict(row.members or {}) if row else {}
            starts = dict(row.joined_at or {}) if row else {}
            for name, origin in scope.items():
                if name in members:
                    continue
                first = existing.get(origin)
                members[name] = (first.members or {}).get(name, "") if first else ""
                if first and name in (first.joined_at or {}):
                    starts[name] = first.joined_at[name]
            if row is None:
                db.execute(
                    state.insert().values(
                        source_plugin="live_monitor",
                        source_key=room,
                        members=members,
                        joined_at=starts,
                    )
                )
            elif members != (row.members or {}):
                db.execute(
                    state.update()
                    .where(source, state.c.source_key == room)
                    .values(members=members, joined_at=starts)
                )


def upgrade(name: str = "") -> None:
    if not name:
        db = op.get_bind()
        _normalize_live_receipts(db)
        _merge_live_members(db)


def downgrade(name: str = "") -> None:
    # The previous schema reads these equivalent identities; don't undo receipts.
    pass
