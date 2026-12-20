"""Persist recipient identities, timeline pages and pin lineage."""

import sqlalchemy as sa
from alembic import op

revision = "ce792d32b461"
down_revision = "81bb625ba103"
branch_labels = None
depends_on = None

STATE = "shared_db_pushsubscriptionstate"
CAPTURE = "shared_db_xtimelinecapture"
DYNAMIC_CAPTURE = "shared_db_dynamictimelinecapture"
ITEM = "shared_db_pushqueueitem"
TARGET = "shared_db_pushqueuetarget"
DYNAMIC = "shared_db_dynamicmonitorstate"


def upgrade(name: str = "") -> None:
    if name:
        return
    op.add_column(DYNAMIC, sa.Column("pinned_queue_item_id", sa.Integer()))
    op.add_column(
        TARGET,
        sa.Column("subscription_id", sa.String(32), nullable=False, server_default=""),
    )
    op.add_column(
        ITEM,
        sa.Column(
            "recipients_retired",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_table(
        CAPTURE,
        sa.Column("username", sa.String(64), primary_key=True),
        sa.Column("tweet_id", sa.String(32), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
    )
    op.create_table(
        DYNAMIC_CAPTURE,
        sa.Column("uid", sa.String(32), primary_key=True),
        sa.Column("dynamic_id", sa.String(64), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
    )
    state = op.create_table(
        STATE,
        sa.Column("source_plugin", sa.String(64), primary_key=True),
        sa.Column("source_key", sa.String(128), primary_key=True),
        sa.Column("members", sa.JSON(none_as_null=True)),
    )

    # Only relationships that exist at upgrade may consume legacy snapshots.
    # In particular, the first edit after the upgrade can add a new recipient.
    db = op.get_bind()
    for plugin, column in (("dynamic", "uid"), ("live", "room_id"), ("x", "username")):
        table = f"shared_db_{plugin}target"
        members = {}
        active = {}
        for target_id, key, enabled in db.execute(
            sa.text(f"SELECT id, {column}, enabled FROM {table}")
        ):
            if plugin == "x":
                key = key.strip().lstrip("@").strip().lower()
            recipients = members.setdefault(key, {})
            if enabled:
                active[target_id] = recipients
        for kind in ("user", "group"):
            for owner, target in db.execute(
                sa.text(f"SELECT {plugin}_target_id, {kind}_id FROM {table}{kind}")
            ):
                if owner in active:
                    active[owner][f"{kind}:{target}"] = ""
        if members:
            db.execute(
                state.insert(),
                [
                    dict(
                        source_plugin=f"{plugin}_monitor", source_key=key, members=scope
                    )
                    for key, scope in members.items()
                ],
            )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table(STATE)
    op.drop_table(DYNAMIC_CAPTURE)
    op.drop_table(CAPTURE)
    op.drop_column(ITEM, "recipients_retired")
    op.drop_column(TARGET, "subscription_id")
    op.drop_column(DYNAMIC, "pinned_queue_item_id")
