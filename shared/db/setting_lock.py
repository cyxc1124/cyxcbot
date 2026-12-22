"""Serialize related edits on one system setting until transaction end."""

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import SystemSetting


async def lock_setting(session: AsyncSession, key: str, default: str) -> None:
    # Materialize the guard even on a fresh installation. The INSERT also takes
    # SQLite's writer lock before the first read.
    dialect = session.get_bind(mapper=SystemSetting).dialect.name
    values = {"key": key, "value": default}
    if dialect in {"mysql", "mariadb"}:
        stmt = mysql_insert(SystemSetting).values(values)
        stmt = stmt.on_duplicate_key_update(key=stmt.inserted.key)
    else:
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        stmt = insert(SystemSetting).values(values).on_conflict_do_nothing()
    await session.execute(stmt)
    # Lock the guard separately before reading any dependent rows. PostgreSQL
    # can otherwise return pre-wait values for the other rows.
    if dialect != "sqlite":
        await session.scalar(
            select(SystemSetting.value)
            .where(SystemSetting.key == key)
            .with_for_update()
        )
