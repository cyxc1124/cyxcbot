"""add unified push queue, channel state, batch, and delivery record tables

Revision ID: f2g3h4i5j6k7
Revises: e1f2g3h4i5j6
Create Date: 2026-12-18 21:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2g3h4i5j6k7"
down_revision: str | Sequence[str] | None = "e1f2g3h4i5j6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    op.create_table(
        "shared_db_pushchannelstate",
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("available", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("unavailable_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("channel"),
    )

    op.create_table(
        "shared_db_pushbatch",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "status", sa.String(length=32), server_default="running", nullable=False
        ),
        sa.Column(
            "created_by", sa.String(length=64), server_default="", nullable=False
        ),
        sa.Column("total_items", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completed_items", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_items", sa.Integer(), server_default="0", nullable=False),
        sa.Column("aborted_items", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "interval_seconds", sa.Integer(), server_default="15", nullable=False
        ),
        sa.Column("at_all", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "abort_requested", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_pushbatch_status_created",
        "shared_db_pushbatch",
        ["status", "created_at"],
    )

    op.create_table(
        "shared_db_pushqueueitem",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("source_plugin", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("source_key", sa.String(length=128), nullable=False),
        sa.Column(
            "source_name", sa.String(length=255), server_default="", nullable=False
        ),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "event_time_reliable",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("enqueue_reason", sa.String(length=64), nullable=False),
        sa.Column(
            "status", sa.String(length=32), server_default="pending", nullable=False
        ),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "source_url", sa.String(length=512), server_default="", nullable=False
        ),
        sa.Column(
            "media_status", sa.String(length=32), server_default="none", nullable=False
        ),
        sa.Column("media_note", sa.Text(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column(
            "at_all_configured",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("current_batch_id", sa.Integer(), nullable=True),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("last_outcome", sa.String(length=32), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["current_batch_id"],
            ["shared_db_pushbatch.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key", name="uq_shared_db_pushqueueitem_dedupe_key"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_pushqueueitem_status_event_time_id",
        "shared_db_pushqueueitem",
        ["status", "event_time", "id"],
    )
    op.create_index(
        "ix_pushqueueitem_platform_event_status",
        "shared_db_pushqueueitem",
        ["platform", "event_type", "status"],
    )
    op.create_index(
        "ix_pushqueueitem_source_status",
        "shared_db_pushqueueitem",
        ["source_plugin", "source_key", "status"],
    )
    op.create_index(
        "ix_pushqueueitem_status_resolved",
        "shared_db_pushqueueitem",
        ["status", "resolved_at"],
    )

    op.create_table(
        "shared_db_pushqueuetarget",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.String(length=128), nullable=False),
        sa.Column(
            "status", sa.String(length=32), server_default="pending", nullable=False
        ),
        sa.Column("part_progress", sa.Integer(), server_default="0", nullable=False),
        sa.Column("total_parts", sa.Integer(), nullable=True),
        sa.Column(
            "plan_fingerprint",
            sa.String(length=128),
            server_default="",
            nullable=False,
        ),
        sa.Column(
            "had_at_all_prefix",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["shared_db_pushqueueitem.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "item_id",
            "target_type",
            "target_id",
            name="uq_pushqueuetarget_item_target",
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_pushqueuetarget_item_status",
        "shared_db_pushqueuetarget",
        ["item_id", "status"],
    )

    op.create_table(
        "shared_db_pushdeliveryrecord",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("queue_item_id", sa.Integer(), nullable=True),
        sa.Column("batch_id", sa.Integer(), nullable=True),
        sa.Column("trigger_mode", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("source_plugin", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("source_key", sa.String(length=128), nullable=False),
        sa.Column(
            "source_name", sa.String(length=255), server_default="", nullable=False
        ),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "source_url", sa.String(length=512), server_default="", nullable=False
        ),
        sa.Column("actor", sa.String(length=64), server_default="", nullable=False),
        sa.Column("target_total", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_succeeded", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_failed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_rejected", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_skipped", sa.Integer(), server_default="0", nullable=False),
        sa.Column("targets_json", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["queue_item_id"],
            ["shared_db_pushqueueitem.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["shared_db_pushbatch.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_pushdeliveryrecord_created_id",
        "shared_db_pushdeliveryrecord",
        ["created_at", "id"],
    )
    op.create_index(
        "ix_pushdeliveryrecord_mode_outcome_created",
        "shared_db_pushdeliveryrecord",
        ["trigger_mode", "outcome", "created_at"],
    )
    op.create_index(
        "ix_pushdeliveryrecord_platform_created",
        "shared_db_pushdeliveryrecord",
        ["platform", "created_at"],
    )


def downgrade(name: str = "") -> None:
    if name:
        return

    op.drop_index(
        "ix_pushdeliveryrecord_platform_created",
        table_name="shared_db_pushdeliveryrecord",
    )
    op.drop_index(
        "ix_pushdeliveryrecord_mode_outcome_created",
        table_name="shared_db_pushdeliveryrecord",
    )
    op.drop_index(
        "ix_pushdeliveryrecord_created_id",
        table_name="shared_db_pushdeliveryrecord",
    )
    op.drop_table("shared_db_pushdeliveryrecord")

    op.drop_index(
        "ix_pushqueuetarget_item_status",
        table_name="shared_db_pushqueuetarget",
    )
    op.drop_table("shared_db_pushqueuetarget")

    op.drop_index(
        "ix_pushqueueitem_status_resolved",
        table_name="shared_db_pushqueueitem",
    )
    op.drop_index(
        "ix_pushqueueitem_source_status",
        table_name="shared_db_pushqueueitem",
    )
    op.drop_index(
        "ix_pushqueueitem_platform_event_status",
        table_name="shared_db_pushqueueitem",
    )
    op.drop_index(
        "ix_pushqueueitem_status_event_time_id",
        table_name="shared_db_pushqueueitem",
    )
    op.drop_table("shared_db_pushqueueitem")

    op.drop_index(
        "ix_pushbatch_status_created",
        table_name="shared_db_pushbatch",
    )
    op.drop_table("shared_db_pushbatch")

    op.drop_table("shared_db_pushchannelstate")
