"""Check the first real file and the copies share no runtime data or DDL."""

import sqlite3
from contextlib import closing

from push_test_database import initialize_push_database
from sqlalchemy import Column, Integer, MetaData, Table, event, text
from sqlalchemy.ext.asyncio import create_async_engine


async def test_empty_database_per_case(tmp_path, pytestconfig):
    metadata = MetaData()
    Table("receipts", metadata, Column("id", Integer, primary_key=True))
    creates = []
    event.listen(metadata, "after_create", lambda *a, **kw: creates.append(1))

    for i in range(3):
        path = tmp_path / f"case-{i}.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        try:
            await initialize_push_database(engine, path, metadata, pytestconfig)
            async with engine.begin() as db:
                assert await db.scalar(text("SELECT count(*) FROM receipts")) == 0
                await db.execute(text("INSERT INTO receipts VALUES (1)"))
                await db.execute(text("CREATE TABLE local_change(id INTEGER)"))
        finally:
            await engine.dispose()
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT id FROM receipts").fetchall() == [(1,)]
    assert creates == [1]
