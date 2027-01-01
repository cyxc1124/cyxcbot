"""Periodic checks report only results valid for the current subscription."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_dynamic_monitor_logging import make_monitor as make_dynamic
from test_push_legacy_time import plugin as plugin
from test_x_monitor_logging import make_monitor as make_x

from shared.monitor.check_cycle import SUCCESS_HEARTBEAT_CYCLES
from utils.x_api.client import XApiClient


@pytest.fixture
def messages():
    lines = []
    sink = logger.add(lambda msg: lines.append(msg.record["message"]), level="DEBUG")
    try:
        yield lines
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("change", ["reload", "replace", "removed"])
async def test_live_valid_http_reply_is_obsolete_before_return(
    plugin, monkeypatch, messages, change
):
    live = plugin("live_monitor", "live_monitor")
    sessions = plugin("live_monitor", "sessions")
    m = live.LiveMonitor(
        live.Config(live_monitor_mapping={"1": ["42"]}),
        dispatcher=SimpleNamespace(begin_collection=AsyncMock()),
    )
    m.is_running = True
    m.last_check_at = "previous"
    m.room_states["1"] = live.LiveRoomState(room_id=1)
    m._sessions = sessions.LiveSessions(m)
    room = SimpleNamespace(
        room_id=1,
        short_room_id=0,
        live_status=sessions.LiveStatus.PREPARING,
        live_start_time=0,
    )
    assert sessions.valid_observation("1", room)

    async def fetch(_):
        if change == "reload":
            m.config = m.config.model_copy()
        elif change == "removed":
            m.config.live_monitor_mapping.clear()
        else:
            m.room_states["1"] = live.LiveRoomState(room_id=1)
        return room, None

    monkeypatch.setattr(sessions.api_manager, "get_room_and_user_info", fetch)
    await m._check_all_targets()
    assert m.last_check_at == "previous"
    assert not any("本轮检查" in line or "待补查" in line for line in messages)


def timeline_owner(plugin, count):
    m = make_x(plugin, count)
    m.dispatcher = MagicMock()
    m._timeline = plugin("x_monitor", "timeline").TweetTimeline(m)
    m.last_check_at = "previous"
    return m


@pytest.mark.parametrize("mode", ["batch", "stagger"])
@pytest.mark.parametrize("change", ["remove", "readd", "session", "new_user_id"])
async def test_x_stale_429_not_counted_as_failure_or_deferred(
    plugin, messages, mode, change
):
    m = timeline_owner(plugin, 1)

    async def collect(name, generation, client):
        if change == "remove":
            m.config.x_monitor_mapping.clear()
        elif change == "readd":
            m._bump_check_generation(name)
        elif change == "session":
            m.client = XApiClient(MagicMock(), "new")
        else:
            m.config.x_user_ids[name] = "999"
        return await client.fetch_user_tweets("1") is not None

    m._timeline.collect = collect
    await (m._check_all_targets() if mode == "batch" else m._check_next_target())
    assert m.last_check_at == "previous"
    assert not any("本轮检查" in line or "待补查" in line for line in messages)


async def test_x_mixed_batch_keeps_active_failures_success_and_deferred(
    plugin, messages, monkeypatch
):
    m = timeline_owner(plugin, 4)
    original = m._check_user_tweets
    first_done = asyncio.Event()

    async def target(name):
        if name == "user4":
            return None
        result = await original(name)
        if name == "user1":
            first_done.set()
        return result

    async def collect(name, generation, client):
        if name == "user2":
            await first_done.wait()
            mapping = dict(m.config.x_monitor_mapping)
            mapping.pop("user1")
            m.config = m.config.model_copy(update={"x_monitor_mapping": mapping})
            return True
        return await client.fetch_user_tweets(m.config.x_user_ids[name]) is not None

    m._timeline.collect = collect
    monkeypatch.setattr(m, "_check_user_tweets", target)
    async with asyncio.timeout(3):
        await m._check_all_targets()
    (summary,) = [line for line in messages if "本轮检查" in line]
    assert "2 个目标, 1 个失败" in summary and "HTTP 429 × 1" in summary
    assert "1 个目标已合并，待补查" in summary
    assert "user1" not in summary and "user3" in summary
    assert m.last_check_at != "previous"


@pytest.mark.parametrize("mode", ["batch", "stagger"])
async def test_dynamic_obsolete_success_does_not_contribute_to_heartbeat(
    plugin, messages, mode
):
    m, _ = make_dynamic(plugin)
    m.last_check_at = "previous"

    async def collect(uid, generation):
        m._bump_check_generation(uid)
        return True

    m._timeline.collect = collect
    for _ in range(SUCCESS_HEARTBEAT_CYCLES):
        await (m._check_all_targets() if mode == "batch" else m._check_next_target())
    assert m.last_check_at == "previous"
    assert not any("检查完成" in line or "运行正常" in line for line in messages)


async def test_obsolete_staggered_tick_cannot_emit_next_round(plugin, messages):
    m = timeline_owner(plugin, 1)

    async def collect(name, generation, client):
        m._cycle_logger.reset()
        m._cycle_logger.record_failure("new")
        return True

    m._timeline.collect = collect
    await m._check_next_target()
    assert m.last_check_at == "previous"
    assert m._cycle_logger.failure_ids == ["new"]
    assert not any("本轮检查" in line for line in messages)


@pytest.mark.parametrize("source", ["x", "dynamic"])
async def test_timeline_rejected_by_storage_is_not_a_fetch_failure(
    plugin, messages, source
):
    timeline = plugin(f"{source}_monitor", "timeline")
    if source == "x":
        monitor = timeline_owner(plugin, 1)
    else:
        monitor, _ = make_dynamic(plugin)
    monitor.last_check_at = "previous"
    monitor._timeline.collect = AsyncMock(side_effect=timeline.StalePoll())
    await monitor._check_all_targets()
    await monitor._check_next_target()
    assert monitor.last_check_at == "previous"
    assert not any("本轮检查" in line or "待补查" in line for line in messages)
    # 保持“立即检查”既有的字段和逐项返回，失效目标不伪装成一次有效检查。
    assert await monitor.run_manual_check() == {
        "checked": [],
        "failed": monitor._target_ids(),
    }
    assert monitor.last_check_at == "previous"


async def test_only_deferred_and_obsolete_results_do_not_become_success(
    plugin, messages, monkeypatch
):
    monitor = timeline_owner(plugin, 2)

    async def check(key):
        if key == "user1":
            monitor._bump_check_generation(key)
            return True
        return None

    monkeypatch.setattr(monitor, "_check_target", check)
    await monitor._check_all_targets()
    (summary,) = [line for line in messages if "本轮检查" in line]
    assert "0 个成功" in summary and "1 个目标已合并，待补查" in summary
    assert monitor.last_check_at == "previous"


@pytest.mark.parametrize("source", ["dynamic", "x"])
async def test_old_batch_never_flushes_new_staggered_cycle(plugin, source, messages):
    if source == "dynamic":
        monitor, _ = make_dynamic(plugin)
    else:
        monitor = timeline_owner(plugin, 1)
    monitor.config.use_stagger_poll = False
    monitor.last_check_at = "previous"

    async def collect(*args):
        monitor.config = monitor.config.model_copy(update={"use_stagger_poll": True})
        monitor._cycle_logger.reset()
        monitor._cycle_logger.record_failure("new")
        return False

    monitor._timeline.collect = collect
    await monitor._check_all_targets()
    assert monitor._cycle_logger.failure_ids == ["new"]
    assert monitor.last_check_at == "previous"
    assert not any("本轮检查" in line for line in messages)


@pytest.mark.parametrize("mode", ["batch", "stagger"])
@pytest.mark.parametrize("already_saved", [True, False])
@pytest.mark.parametrize("status", [200, 429])
async def test_x_first_resolved_identity_keeps_real_timeline_result(
    plugin, messages, mode, already_saved, status
):
    from utils.x_api.models import XUser

    monitor = timeline_owner(plugin, 1)
    monitor.config.x_user_ids.clear()
    assert not monitor._user_ids
    row = SimpleNamespace(
        id=1,
        name="User",
        user_id="42" if already_saved else None,
        created_at=None,
        updated_at=None,
    )
    db = monitor.dispatcher.session.return_value.__aenter__.return_value
    db.get = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row))
    db.begin = MagicMock()
    db.scalar = AsyncMock(return_value=row.id)
    monitor.dispatcher.begin_collection = AsyncMock()
    monitor.client.get_user_by_username = AsyncMock(
        return_value=XUser("42", "user1", "User")
    )
    response = monitor.client.session.get.return_value.__aenter__.return_value
    response.status = status
    response.json = AsyncMock(return_value={"data": [], "meta": {"result_count": 0}})
    await (
        monitor._check_all_targets()
        if mode == "batch"
        else monitor._check_next_target()
    )
    assert monitor.config.x_user_ids["user1"] == monitor._user_ids["user1"] == "42"
    assert monitor.client.get_user_by_username.await_count == int(not already_saved)
    assert db.scalar.await_count == int(not already_saved)
    assert monitor.session.get.call_args.args[0].endswith("/users/42/tweets")
    assert monitor.last_check_at != "previous"
    (summary,) = [line for line in messages if "本轮检查" in line]
    assert ("全部成功" if status == 200 else "HTTP 429 × 1") in summary


@pytest.mark.parametrize("replace_config", [True, False])
async def test_x_first_identity_must_be_confirmed_in_this_config(
    plugin, messages, replace_config
):
    monitor = timeline_owner(plugin, 1)
    monitor.config.x_user_ids.clear()

    async def collect(name, generation, client):
        if replace_config:
            monitor.config = monitor.config.model_copy()
            monitor._user_ids[name] = "42"
        monitor.config.x_user_ids[name] = "42"
        return await client.fetch_user_tweets("42") is not None

    monitor._timeline.collect = collect
    await monitor._check_all_targets()
    assert monitor.last_check_at == "previous"
    assert not any("本轮检查" in line for line in messages)
