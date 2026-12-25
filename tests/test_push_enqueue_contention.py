"""An owned SQLite enqueue retries with a fresh transaction after contention."""

import asyncio

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env

from shared.push import queue_store


async def test_owned_enqueue_recovers_from_short_writer_conflict(api_env, monkeypatch):
    dispatcher = api_env["dispatcher"]
    request = _claim_request("10001")
    contention = asyncio.Event()
    actual_ingest = queue_store.ingest

    async def observe(*args, **kwargs):
        try:
            return await actual_ingest(*args, **kwargs)
        except OperationalError as exc:
            assert queue_store.sqlite_contention(exc)
            contention.set()
            raise

    monkeypatch.setattr(queue_store, "ingest", observe)
    async with dispatcher.session() as other:
        engine = other.get_bind()
        if engine.dialect.name != "sqlite":
            pytest.skip("SQLite writer behavior")

        def short_timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

        event.listen(engine, "checkout", short_timeout)
        try:
            await other.execute(text("BEGIN IMMEDIATE"))
            async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
                enqueue = tasks.create_task(dispatcher.store.enqueue(request))
                await contention.wait()
                await other.rollback()
            assert enqueue.result().action == "created"
            replay = await dispatcher.store.enqueue(request)
            assert replay.item_id == enqueue.result().item_id
            assert await dispatcher.store.count_pending() == 1
        finally:
            event.remove(engine, "checkout", short_timeout)
