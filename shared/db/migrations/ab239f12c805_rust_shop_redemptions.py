"""Persist Rust shop redemption identities and delivery outcomes."""

import sqlalchemy as sa
from alembic import context, op

from shared.db.redemption_schema import REDEMPTIONS, has_shop_redemption

revision = "ab239f12c805"
down_revision = "bf23e378ab04"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode() and has_shop_redemption(sa.inspect(op.get_bind()))
    ):
        return
    REDEMPTIONS.create(op.get_bind())


def downgrade(name: str = "") -> None:
    if name or (
        not context.is_offline_mode()
        and not has_shop_redemption(sa.inspect(op.get_bind()))
    ):
        return
    op.drop_table(REDEMPTIONS.name)
