"""Index AI image cache by retention order.

Revision ID: e1f2g3h4i5j6
Revises: d0e1f2g3h4i5
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e1f2g3h4i5j6"
down_revision: str | Sequence[str] | None = "d0e1f2g3h4i5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.create_index(
        "ix_aiimagecache_edited_used_id",
        "shared_db_aiimagecache",
        ["edited_at", "used_at", "id"],
    )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_index("ix_aiimagecache_edited_used_id", table_name="shared_db_aiimagecache")
