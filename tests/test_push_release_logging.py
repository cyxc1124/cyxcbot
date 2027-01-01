"""A failed release must be observable without turning cancellation into success."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.push import dispatcher  # noqa: E402


@pytest.mark.parametrize("mode", ["waiter", "background", "cancel", "success"])
async def test_release_logging_preserves_handoff_and_cancellation(monkeypatch, mode):
    owner = dispatcher.PushDispatcher()
    entered, resume = asyncio.Event(), asyncio.Event()
    claim = object()

    async def interrupted(active, ticket):
        active.claim = claim
        raise dispatcher.DispatchAbortedError("批次已中止")

    @asynccontextmanager
    async def transaction():
        yield
        entered.set()
        await resume.wait()
        if mode != "success":
            raise RuntimeError("private-release-marker")

    db = SimpleNamespace(begin=transaction)
    retire = AsyncMock()
    recover = AsyncMock()
    monkeypatch.setattr(owner, "_claim_plan", interrupted)
    monkeypatch.setattr(owner, "session", lambda: nullcontext(db))
    monkeypatch.setattr(dispatcher.outbox, "retire_claim", retire)
    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", recover)
    records = []
    sink = dispatcher.logger.add(records.append, level="WARNING")
    try:
        task = owner._launch(42, "ticket", automatic=True)
        await asyncio.wait_for(entered.wait(), 2)
        if mode == "cancel":
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        resume.set()
        if mode == "waiter":
            await owner.wait_for_batch(42)
        else:
            done, _ = await asyncio.wait([task], timeout=2)
            assert task in done
        if mode == "cancel":
            assert task.cancelled()
        else:
            assert task.result() is None
    finally:
        resume.set()
        dispatcher.logger.remove(sink)
    assert 42 not in owner._active_batches
    retire.assert_awaited_once_with(db, claim)
    if mode == "success":
        recover.assert_awaited_once_with(42, staged_only=True)
        assert not records
    else:
        recover.assert_not_awaited()
        (warning,) = records
        assert warning.record["exception"] is None
        assert "批次 42" in warning and "释放执行权" in warning
        assert "RuntimeError" in warning and "等待后续恢复" in warning
        assert "private-release-marker" not in warning
