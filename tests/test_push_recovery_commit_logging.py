"""Only durable queue recovery is reported as completed."""

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.push import queue_store, recovery  # noqa: E402


@pytest.fixture
async def recovered(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE recovered (batch_id INTEGER)"))

    async def settle(store, db, now, *, batch_id, **kwargs):
        await db.execute(text("INSERT INTO recovered VALUES (:bid)"), {"bid": batch_id})
        return 2, 1

    monkeypatch.setattr(recovery, "recover_interrupted", settle)
    monkeypatch.setattr(queue_store, "get_session", sessions)
    logs = []
    sink = queue_store.logger.add(
        lambda line: logs.append(line.record["message"]),
        filter=lambda record: record["message"].startswith("恢复推送队列"),
    )
    try:
        yield queue_store.PushQueueStore(), sessions, logs
    finally:
        queue_store.logger.remove(sink)
        await engine.dispose()


@pytest.mark.parametrize("end", ["commit", "rollback", "commit_error"])
async def test_recovery_message_waits_for_outer_transaction(recovered, end):
    store, sessions, logs = recovered
    async with sessions() as db:
        await db.begin()
        # Make the outer transaction physical before the first SQLite savepoint.
        await db.execute(text("DELETE FROM recovered"))
        async with db.begin_nested():
            assert await store.recover_interrupted_items(session=db, batch_id=4) == (
                2,
                1,
            )
            assert not logs
        assert not logs
        if end == "commit":
            await db.commit()
        elif end == "rollback":
            await db.rollback()
        else:

            def fail(session):
                raise RuntimeError("commit failed")

            event.listen(db.sync_session, "before_commit", fail, once=True)
            with pytest.raises(RuntimeError, match="commit failed"):
                await db.commit()
            await db.rollback()

        async with db.begin():
            assert await db.scalar(text("SELECT count(*) FROM recovered")) == int(
                end == "commit"
            )
        assert len(logs) == int(end == "commit")


async def test_recovery_with_own_transaction_reports_once(recovered):
    store, sessions, logs = recovered
    assert await store.recover_interrupted_items(batch_id=4) == (2, 1)
    assert logs == ["恢复推送队列：1 个未完成批次已中止，2 条消息已回到待发送"]


async def test_rolled_back_savepoint_does_not_report_on_outer_commit(recovered):
    store, sessions, logs = recovered
    async with sessions() as db, db.begin():
        await db.execute(text("DELETE FROM recovered"))
        savepoint = await db.begin_nested()
        await store.recover_interrupted_items(session=db, batch_id=4)
        await savepoint.rollback()
        assert not logs
    assert not logs
