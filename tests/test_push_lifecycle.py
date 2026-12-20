"""Process ownership of startup, config publication and shutdown."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event, text
from test_push_queue import isolated_push_db as _isolated_push_db

from admin import startup
from shared.adapter import official_runtime
from shared.config import service
from shared.db.models import DynamicTarget, DynamicTargetGroup, SystemSetting
from shared.push import CHANNEL_ONEBOT, ChannelAvailabilityService, channel_state
from shared.push.channel_state import RuntimePhase

isolated_push_db = _isolated_push_db


async def test_shutdown_owns_deferred_reload_and_rolls_back(
    isolated_push_db, monkeypatch
):
    from plugins.dynamic_monitor import dynamic_monitor as monitor

    factory, _ = isolated_push_db
    cfg = service.ConfigService()
    channels = ChannelAvailabilityService()
    ready, connect, stops = [], [], []
    driver = SimpleNamespace(
        _lifespan=SimpleNamespace(on_ready=ready.append),
        on_shutdown=stops.append,
        on_bot_connect=connect.append,
        on_bot_disconnect=Mock(),
    )
    bot = object()
    monkeypatch.setattr(startup, "driver", driver)
    monkeypatch.setattr(startup, "_register_push_cleanup_job", Mock())
    monkeypatch.setattr(channel_state, "_hooks_installed", None)
    monkeypatch.setattr(channel_state, "_service_instance", channels)
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(service, "get_session", factory)
    monkeypatch.setattr(service.ConfigService, "_instance", cfg)
    monkeypatch.setattr(official_runtime, "apply_official_runtime", AsyncMock())
    monkeypatch.setattr(monitor, "_config_reload_registered", False)
    monkeypatch.setattr(monitor, "dynamic_monitor_instance", None)
    monkeypatch.setattr(monitor.DynamicMonitor, "start_monitoring", AsyncMock())
    async with factory() as db, db.begin():
        db.add(
            DynamicTarget(
                uid="100", name="test", groups=[DynamicTargetGroup(group_id="1001")]
            )
        )

        @event.listens_for(db.get_bind(), "checkout")
        def short_timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

    async with factory() as db, db.begin():
        await db.execute(text("BEGIN IMMEDIATE"))
        await startup.init_shared_services()
        assert channels.phase == RuntimePhase.RECOVERING
        for cb in ready:
            await cb()
        await monitor.start_dynamic_monitor()
        assert monitor.dynamic_monitor_instance is None
        assert monitor._on_config_reload in cfg._reload_callbacks

    entered = asyncio.Event()
    load = cfg._load_settings

    async def pause_in_transaction(db):
        result = await load(db)
        db.add(SystemSetting(key="live_monitor_interval", value="180"))
        await db.flush()
        entered.set()
        await asyncio.Event().wait()
        return result

    monkeypatch.setattr(cfg, "_load_settings", pause_in_transaction)
    async with asyncio.timeout(5):
        connection = asyncio.create_task(connect[0](bot))
        await entered.wait()
        for stop in reversed(stops):
            await stop()
        await connection
        assert cfg._reload_task.done()
        assert channels.phase == RuntimePhase.CLOSED
        assert await cfg.get_setting("live_monitor_interval") is None
        await startup.init_shared_services()
        await connect[0](bot)
        with pytest.raises(RuntimeError, match="配置服务已关闭"):
            await cfg.reload()
        assert not cfg._reload_callbacks
        assert not channels.is_available(CHANNEL_ONEBOT)
        monitor.DynamicMonitor.start_monitoring.assert_not_awaited()
        official_runtime.apply_official_runtime.assert_not_awaited()
        startup._register_push_cleanup_job.assert_not_called()


async def test_cancelled_waiter_and_repeated_start_keep_one_owner(isolated_push_db):
    channels = ChannelAvailabilityService()
    assert channels.phase == RuntimePhase.INITIALIZING
    entered, release = asyncio.Event(), asyncio.Event()
    phases = []

    async def recover():
        phases.append(channels.phase)
        entered.set()
        await release.wait()

    def on_ready():
        phases.append(channels.phase)

    async with asyncio.timeout(3):
        first = asyncio.create_task(
            channels.initialize_queue(recover, on_ready=on_ready)
        )
        await entered.wait()
        other = asyncio.create_task(
            channels.initialize_queue(recover, on_ready=on_ready)
        )
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not channels.ready
        release.set()
        assert await other
        assert await channels.initialize_queue(recover, on_ready=on_ready)
        assert channels.ready
        await channels.record_channel_connected(CHANNEL_ONEBOT)
        channels.begin_shutdown()
        assert channels.phase == RuntimePhase.STOPPING
        assert not channels.is_available(CHANNEL_ONEBOT)
        await asyncio.gather(
            channels.record_process_shutdown(), channels.record_process_shutdown()
        )
        assert channels.phase == RuntimePhase.CLOSED
        assert not await channels.initialize_queue(recover, on_ready=on_ready)
        assert phases == [RuntimePhase.RECOVERING, RuntimePhase.READY]


async def test_shutdown_joins_callback_that_swallows_cancel(
    isolated_push_db, monkeypatch
):
    cfg = service.ConfigService()
    channels = ChannelAvailabilityService()
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    later = AsyncMock()
    monkeypatch.setattr(cfg, "load", AsyncMock(return_value=cfg.get_snapshot()))

    async def slow_callback(_snapshot):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()

    cfg.register_reload_callback(slow_callback)
    cfg.register_reload_callback(later)
    assert await channels.initialize_queue(AsyncMock(), on_stopping=cfg.stop_reloads)
    async with asyncio.timeout(3):
        reload = asyncio.create_task(cfg.reload())
        await entered.wait()
        coalesced = asyncio.create_task(cfg.reload())
        closing = asyncio.create_task(channels.record_process_shutdown())
        await draining.wait()
        assert not closing.done()
        release.set()
        await asyncio.gather(closing, reload, coalesced)
        cfg.load.assert_awaited_once()
        later.assert_not_awaited()


async def test_independently_cancelled_callback_does_not_skip_next(monkeypatch):
    cfg = service.ConfigService()
    later = AsyncMock()
    monkeypatch.setattr(cfg, "load", AsyncMock(return_value=cfg.get_snapshot()))
    cfg.register_reload_callback(AsyncMock(side_effect=asyncio.CancelledError))
    cfg.register_reload_callback(later)
    await cfg.reload()
    later.assert_awaited_once_with(cfg.get_snapshot())


async def test_shutdown_drains_independent_hook_and_rejects_old_driver(
    isolated_push_db, monkeypatch
):
    old, new = ChannelAvailabilityService(), ChannelAvailabilityService()
    connect, stops = [], []
    driver = SimpleNamespace(
        on_shutdown=stops.append,
        on_bot_connect=connect.append,
        on_bot_disconnect=Mock(),
    )
    monkeypatch.setattr(channel_state, "_hooks_installed", None)
    monkeypatch.setattr(channel_state, "_service_instance", old)
    channel_state.install_channel_lifecycle_hooks(driver)
    monkeypatch.setattr(channel_state, "_service_instance", new)
    bot = object()
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: [bot])
    entered, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    late = AsyncMock()

    async def slow_disconnect(_channel):
        entered.set()
        await release.wait()
        exited.set()

    old.register_disconnect_callback(slow_disconnect)
    old.register_disconnect_callback(late)
    async with asyncio.timeout(3):
        await connect[0](bot)
        assert old.is_available(CHANNEL_ONEBOT)
        hook = asyncio.create_task(
            old.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
        )
        await entered.wait()
        hook.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hook
        assert not exited.is_set()
        closing = asyncio.create_task(stops[0]())
        await asyncio.sleep(0)
        assert old.stopping and not closing.done()
        release.set()
        await closing
        assert exited.is_set()
        await connect[0](bot)
        assert old.phase == RuntimePhase.CLOSED
        assert new.phase == RuntimePhase.INITIALIZING
        assert not new.is_available(CHANNEL_ONEBOT)
        late.assert_not_awaited()


async def test_ready_callback_runs_after_successful_retry(isolated_push_db):
    channels = ChannelAvailabilityService()
    calls = []

    async def recover():
        calls.append("recover")
        if len(calls) == 1:
            raise RuntimeError("temporary lock")

    assert not await channels.initialize_queue(
        recover, on_ready=lambda: calls.append("ready")
    )
    assert calls == ["recover"] and not channels.ready
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    assert channels.ready
    assert calls == ["recover", "recover", "ready"]
    await channels.record_process_shutdown()
