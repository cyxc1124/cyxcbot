"""Start a preparation stop while the abort transaction holds the SQLite writer."""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_collection import _online

from shared.db.models import PushDispatchJob
from shared.push import ReleaseValidationResult


async def test_abort_unverifiable_sqlite(platform_env, monkeypatch):
    d, h, _ = await _online(platform_env)
    async with d.session() as db:
        engine = db.get_bind()
        if engine.dialect.name != "sqlite":
            pytest.skip("SQLite writer")
    item = (await d.store.enqueue(claim_request("10001"))).item_id
    started, locked, contended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    execute = AsyncSession.execute

    async def validate(_):
        started.set()
        await locked.wait()
        return ReleaseValidationResult("unverifiable", "暂时无法核实")

    async def hold(db, stmt, *args, **kwargs):
        result = await execute(db, stmt, *args, **kwargs)
        if (
            not locked.is_set()
            and stmt.is_update
            and stmt.table.name == PushDispatchJob.__tablename__
        ):
            locked.set()
            await contended.wait()
            await asyncio.sleep(0.02)
        return result

    @event.listens_for(engine, "before_cursor_execute")
    def watch(conn, cursor, sql, *args):
        if (
            locked.is_set()
            and sql.startswith("UPDATE shared_db_pushdispatchjob SET updated_at=")
            and "RETURNING" in sql
        ):
            contended.set()

    @event.listens_for(engine, "checkout")
    def fast(conn, *args):
        if contended.is_set():
            conn.execute("PRAGMA busy_timeout=100").close()

    h.validation_fn = validate
    bid = (await d.release_items([item], interval_seconds=1)).batch_id
    async with asyncio.timeout(5):
        await started.wait()
        monkeypatch.setattr(AsyncSession, "execute", hold)
        assert (await d.abort_batch(bid, wait_for_completion=False)).abort_requested
        assert contended.is_set()
        await d.wait_for_batch(bid)
        batch = await d.get_batch(bid)
        with closing(sqlite3.connect(engine.url.database, timeout=0.2)) as extra:
            extra.execute("BEGIN IMMEDIATE")
            extra.rollback()
        assert batch.status == "aborted" and batch.aborted_items == 1
