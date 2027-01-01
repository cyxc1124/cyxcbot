"""One safe startup warning stream shared by connection and timer retries."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules


@pytest.fixture
def runtime(monkeypatch):
    config_service, *_ = _ensure_real_db_modules()
    from shared.push import channel_state

    channels = channel_state.ChannelAvailabilityService()
    # Drive retries directly so elapsed wall time cannot change the attempt count.
    monkeypatch.setattr(channels, "_retry_startup", asyncio.Event().wait)
    monkeypatch.setattr(channel_state, "has_runtime_bots", lambda _: False)
    monkeypatch.setattr(
        channels, "_persist", AsyncMock(side_effect=lambda state: state)
    )
    records = []
    sink = logger.add(records.append, level="INFO", diagnose=True)
    try:
        yield channel_state, channels, config_service(), records
    finally:
        logger.remove(sink)
    assert all("private-marker" not in row for row in records)


@pytest.mark.parametrize("phase", ["恢复配置与队列", "启动调度器"])
async def test_reconnect_burst_stays_offline_and_recovers_once(
    runtime, phase, monkeypatch
):
    module, channels, _, records = runtime
    now = 0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    recover, ready = AsyncMock(), Mock()
    failed_step = recover if phase == "恢复配置与队列" else ready
    failed_step.side_effect = OSError("private-marker")
    try:
        assert not await channels.initialize_queue(recover, on_ready=ready)
        now = 59
        for _ in range(19):
            state = await channels.record_channel_connected(
                module.CHANNEL_ONEBOT, verify_connected=True
            )
            assert not state.available and not channels.ready
        assert recover.await_count == 20
        assert len(records) == 1
        assert phase in records[0] and "OSError" in records[0]
        assert records[0].record["exception"] is None

        now = 60
        failed_step.side_effect = TimeoutError("private-marker")
        assert not await channels._ensure_started()
        assert len(records) == 2
        assert "累计失败 21 次" in records[1] and "TimeoutError" in records[1]

        failed_step.side_effect = None
        assert await channels._ensure_started()
        assert await channels._ensure_started()
        assert channels.ready and recover.await_count == 22
        assert len(records) == 3
        assert "启动恢复完成" in records[-1] and "累计失败 21 次" in records[-1]
        assert [line.record["level"].name for line in records] == [
            "WARNING",
            "WARNING",
            "INFO",
        ]
    finally:
        await channels.record_process_shutdown()


async def test_startup_database_errors_are_not_reported_again_by_admin_or_reload(
    runtime, monkeypatch
):
    from admin import startup
    from shared import push
    from shared.config import service

    module, channels, cfg, records = runtime
    monkeypatch.setattr(push, "get_channel_availability_service", lambda: channels)
    monkeypatch.setattr(push, "install_channel_lifecycle_hooks", Mock())
    monkeypatch.setattr(startup, "_register_push_shutdown_hook", Mock())
    monkeypatch.setattr(startup, "driver", Mock(_lifespan=None))
    monkeypatch.setattr(service, "get_config_service", lambda: cfg)
    monkeypatch.setattr(cfg, "load", AsyncMock(side_effect=OSError("private-marker")))
    records.clear()
    try:
        await startup.init_shared_services()
        await channels.record_channel_connected(
            module.CHANNEL_ONEBOT, verify_connected=True
        )
        assert not channels.ready and cfg.load.await_count == 2
        assert len(records) == 1 and "OSError" in records[0]
        # A normal reload still reports its own failure.
        with pytest.raises(OSError):
            await cfg.reload()
        assert any("配置热重载" in row and "执行失败" in row for row in records)
    finally:
        await channels.record_process_shutdown()
    assert not any("启动恢复完成" in row for row in records)


@pytest.mark.parametrize(
    ("leader", "joiner", "expected"),
    [(True, False, 1), (False, True, 1), (False, False, 1), (True, True, 0)],
)
async def test_shared_read_failure_reports_once_if_any_regular_reload(
    runtime, monkeypatch, leader, joiner, expected
):
    _, _, cfg, records = runtime
    started, release = asyncio.Event(), asyncio.Event()

    async def read():
        started.set()
        await release.wait()
        raise OSError("private-marker")

    load = AsyncMock(side_effect=read)
    monkeypatch.setattr(cfg, "load", load)
    async with asyncio.timeout(2):
        first = asyncio.create_task(cfg.reload(startup_retry=leader))
        await started.wait()
        second = asyncio.create_task(cfg.reload(startup_retry=joiner))
        await asyncio.sleep(0)
        assert cfg._reload_pending
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(result, OSError) for result in results)
    assert load.await_count == 1

    # 上次合并的普通请求不能让之后独立的启动重试也额外报错。
    with pytest.raises(OSError):
        await cfg.reload(startup_retry=True)
    errors = [row for row in records if row.record["level"].name == "ERROR"]
    assert len(errors) == expected
    assert all("配置热重载，执行失败（OSError）" in row for row in errors)
