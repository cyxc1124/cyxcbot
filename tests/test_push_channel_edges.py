"""Runtime hooks must follow actual connections across lock waits and failed commits."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text
from test_push_queue import _MutableClock
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.push import CHANNEL_ONEBOT, ChannelAvailabilityService, channel_state

isolated_push_db = _isolated_push_db


@pytest.fixture
async def runtime(isolated_push_db, monkeypatch):
    session, _ = isolated_push_db
    clock = _MutableClock(datetime(2026, 12, 18, 10, tzinfo=timezone.utc))
    svc = ChannelAvailabilityService(clock=clock)
    await svc.record_process_startup()
    bots = [object()]
    callback = AsyncMock()
    svc.register_disconnect_callback(callback)
    hooks = {}

    def register(func):
        hooks[func.__name__] = func
        return func

    monkeypatch.setattr(channel_state, "_hooks_installed", False)
    monkeypatch.setattr(channel_state, "get_channel_availability_service", lambda: svc)
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: list(bots))
    channel_state.install_channel_lifecycle_hooks(
        SimpleNamespace(
            on_bot_connect=register, on_bot_disconnect=register, on_shutdown=register
        )
    )

    # Exercise SQLite's real write contention without waiting five seconds per attempt.
    async with session() as db:
        if db.get_bind().dialect.name == "sqlite":

            @event.listens_for(db.get_bind(), "checkout")
            def short_timeout(conn, *_):
                conn.execute("PRAGMA busy_timeout = 5").close()

    yield SimpleNamespace(
        svc=svc,
        clock=clock,
        bots=bots,
        callback=callback,
        session=session,
        connect=hooks["_on_push_bot_connect"],
        disconnect=hooks["_on_push_bot_disconnect"],
        shutdown=hooks["_on_push_shutdown"],
    )
    svc.reset_memory()


async def _persisted():
    states = await ChannelAvailabilityService().load_from_db()
    return states[CHANNEL_ONEBOT]


@pytest.mark.parametrize("overlap", [False, True])
async def test_contended_disconnect_rechecks_continuity(runtime, overlap):
    r = runtime
    a, b, c = r.bots[0], object(), object()
    r.bots.append(b)
    await r.connect(a)
    before = r.svc.get_state(CHANNEL_ONEBOT)
    async with r.svc._lock:
        r.bots.remove(a)
        first = asyncio.create_task(r.disconnect(a))
        await asyncio.sleep(0)
        assert not first.done()
        r.clock.advance(seconds=5)
        if not overlap:
            r.bots.remove(b)
        r.bots.append(c)
    await first
    await r.disconnect(b if not overlap else a)
    await r.connect(c)
    after = r.svc.get_state(CHANNEL_ONEBOT)
    assert after.available and after == await _persisted()
    decision = r.svc.decide_for_channel(
        CHANNEL_ONEBOT, before.recovered_at + timedelta(seconds=2)
    )
    if overlap:
        assert after.epoch == before.epoch and after.recovered_at == before.recovered_at
        assert decision.action == "auto"
        r.callback.assert_not_awaited()
    else:
        assert after.epoch == before.epoch + 1 and after.recovered_at == r.clock.current
        assert decision.action == "queue"
        r.callback.assert_awaited_once_with(CHANNEL_ONEBOT)


async def test_sqlite_busy_retries_without_another_hook(runtime):
    r = runtime
    bot = r.bots[0]
    recovery = r.clock.current
    async with r.session() as db, db.begin():
        await db.execute(text("BEGIN IMMEDIATE"))
        await r.connect(bot)
        assert not r.svc.is_available(CHANNEL_ONEBOT)
        retry = r.svc._retries[CHANNEL_ONEBOT]
        r.clock.advance(minutes=2)
        await r.connect(bot)
        assert r.svc._retries[CHANNEL_ONEBOT] is retry
    await asyncio.wait_for(retry, timeout=3)
    after = r.svc.get_state(CHANNEL_ONEBOT)
    assert after.available and after == await _persisted()
    assert after.recovered_at == recovery
    assert r.svc.decide_for_channel(CHANNEL_ONEBOT, recovery).action == "auto"
    assert not r.svc._retries

    async with r.session() as db, db.begin():
        await db.execute(text("BEGIN IMMEDIATE"))
        r.bots.clear()
        lost = r.clock.current
        await r.disconnect(bot)
        r.clock.advance(minutes=2)
        await r.disconnect(bot)
        assert not r.svc.is_available(CHANNEL_ONEBOT)
        retry = r.svc._retries[CHANNEL_ONEBOT]
    await asyncio.wait_for(retry, timeout=3)
    offline = await _persisted()
    assert not offline.available and offline.unavailable_since == lost
    assert offline.epoch == after.epoch + 1
    r.callback.assert_awaited_once_with(CHANNEL_ONEBOT)


@pytest.mark.parametrize("action", ["replace", "leave", "shutdown"])
async def test_pending_connect_rechecks_bots_and_stops_on_shutdown(runtime, action):
    r = runtime
    bot = r.bots[0]
    async with r.session() as db, db.begin():
        await db.execute(text("BEGIN IMMEDIATE"))
        await r.connect(bot)
        retry = r.svc._retries[CHANNEL_ONEBOT]
    r.clock.advance(minutes=1)
    if action == "shutdown":
        await asyncio.wait_for(r.shutdown(), timeout=2)
        await r.connect(bot)
        assert retry.done() and not r.svc._retries
    else:
        r.bots[:] = [object()] if action == "replace" else []
        await asyncio.wait_for(retry, timeout=3)
    state = r.svc.get_state(CHANNEL_ONEBOT)
    assert state == await _persisted()
    assert state.available == (action == "replace")
    if state.available:
        assert state.recovered_at == r.clock.current


async def test_new_connect_during_commit_supersedes_old_result(runtime, monkeypatch):
    r = runtime
    old, new = r.bots[0], object()
    await r.connect(old)
    before = r.svc.get_state(CHANNEL_ONEBOT)
    entered = asyncio.Event()
    resume = asyncio.Event()
    persist = r.svc._persist

    async def pause(target):
        state = await persist(target)
        entered.set()
        await resume.wait()
        return state

    monkeypatch.setattr(r.svc, "_persist", pause)
    pending = asyncio.create_task(r.connect(old))
    await entered.wait()
    r.clock.advance(minutes=1)
    r.bots[:] = [new]
    current = asyncio.create_task(r.connect(new))
    await asyncio.sleep(0)
    assert not r.svc.is_available(CHANNEL_ONEBOT)
    resume.set()
    await asyncio.gather(pending, current)
    after = await _persisted()
    assert after == r.svc.get_state(CHANNEL_ONEBOT)
    assert after.available and after.epoch == before.epoch + 1
    assert after.recovered_at == r.clock.current
    r.callback.assert_awaited_once_with(CHANNEL_ONEBOT)


async def test_failed_disconnect_does_not_overwrite_a_newer_connection(runtime):
    r = runtime
    old = r.bots[0]
    await r.connect(old)
    before = r.svc.get_state(CHANNEL_ONEBOT)
    async with r.session() as db, db.begin():
        await db.execute(text("BEGIN IMMEDIATE"))
        r.bots.clear()
        await r.disconnect(old)
        assert not r.svc.is_available(CHANNEL_ONEBOT)
        retry = r.svc._retries[CHANNEL_ONEBOT]
    r.clock.advance(minutes=1)
    r.bots.append(object())
    await r.connect(r.bots[0])
    restored = r.svc.get_state(CHANNEL_ONEBOT)
    assert restored.available and restored.epoch == before.epoch + 1
    assert restored.recovered_at == r.clock.current
    r.clock.advance(minutes=1)
    await asyncio.wait_for(retry, timeout=3)
    assert r.svc.get_state(CHANNEL_ONEBOT) == restored == await _persisted()
    r.callback.assert_awaited_once_with(CHANNEL_ONEBOT)


async def test_heartbeat_recovery_requires_last_active_onebot(runtime, monkeypatch):
    from nonebot.adapters.onebot.v11 import Message
    from nonebot.adapters.onebot.v11.event import HeartbeatMetaEvent

    from shared.adapter import outbound

    r = runtime
    a, b = SimpleNamespace(self_id="1"), SimpleNamespace(self_id="2")
    r.bots[:] = [a, b]
    await r.connect(a)
    before = r.svc.get_state(CHANNEL_ONEBOT)

    async def report(bot, online):
        event = HeartbeatMetaEvent(
            time=int(r.clock.current.timestamp()),
            self_id=int(bot.self_id),
            post_type="meta_event",
            meta_event_type="heartbeat",
            status={"online": online, "good": online},
            interval=5000,
        )
        await channel_state._on_push_heartbeat(bot, event)
        return r.svc.get_state(CHANNEL_ONEBOT)

    assert (await report(a, False)).available
    assert not channel_state.onebot_push_available(a)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: r.bots)
    a.send_group_msg = AsyncMock()
    b.send_group_msg = AsyncMock(return_value={"message_id": 123})
    await outbound.send_group("10001", Message("在线对照"))
    a.send_group_msg.assert_not_awaited()
    b.send_group_msg.assert_awaited_once()
    assert r.svc.get_state(CHANNEL_ONEBOT).epoch == before.epoch
    assert not (await report(b, False)).available
    r.clock.advance(minutes=1)
    after = await report(a, True)
    assert after.available and after.recovered_at == r.clock.current
    assert after.epoch > before.epoch and r.callback.await_count == 1
    r.clock.advance(minutes=1)
    assert (await report(a, True)).recovered_at == after.recovered_at
    replacement = SimpleNamespace(self_id="1")
    r.bots[:] = [replacement, b]
    await r.connect(replacement)
    assert (await report(a, False)).available
    assert channel_state.onebot_push_available(replacement)
