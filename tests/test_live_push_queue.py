"""Tests for PR 8 (#464): Bilibili live monitor session-aware recovery & unified push queue."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_config_service_load_perf import _ensure_real_db_modules  # noqa: E402

_ensure_real_db_modules()

from plugins.live_monitor import live_monitor as lm_mod  # noqa: E402
from plugins.live_monitor import push_handler as lm_push_handler_mod  # noqa: E402
from plugins.live_monitor import sender as lm_sender_mod  # noqa: E402
from plugins.live_monitor import state_store as lm_state_mod  # noqa: E402
from plugins.live_monitor.config import Config  # noqa: E402
from plugins.live_monitor.live_monitor import LiveMonitor  # noqa: E402
from plugins.live_monitor.models import LiveRoomState  # noqa: E402
from shared.db.models import LiveMonitorState, Model  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_ONEBOT,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLATFORM_BILIBILI,
    PLUGIN_LIVE_MONITOR,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    REASON_LIVE_RECOVERY,
    TRIGGER_MODE_AUTO,
    ChannelAvailabilityService,
    PlannedTarget,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    TargetRateLimiter,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import dispatcher as dispatcher_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo  # noqa: E402


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, 1, hour, minute, 0, tzinfo=timezone.utc)


def _room(
    room_id: int = 777,
    *,
    status: LiveStatus,
    start_ts: int = 0,
    title: str = "晚间直播",
) -> RoomInfo:
    return RoomInfo(
        uid=888,
        room_id=room_id,
        short_room_id=0,
        area_id=1,
        area_name="日常",
        parent_area_id=1,
        parent_area_name="娱乐",
        live_status=status,
        live_start_time=start_ts,
        online=100,
        title=title,
        cover="",
    )


def _user(uid: int = 888, name: str = "测试主播") -> UserInfo:
    return UserInfo(uid=uid, name=name, face="")


@pytest.fixture
async def live_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "live_push_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Model.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _get_session():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(channel_state_mod, "get_session", _get_session)
    monkeypatch.setattr(queue_store_mod, "get_session", _get_session)
    monkeypatch.setattr(dispatcher_mod, "get_session", _get_session)
    monkeypatch.setattr(lm_mod, "get_session", _get_session)
    monkeypatch.setattr(lm_state_mod, "get_session", _get_session)
    monkeypatch.setattr("shared.push.media.PUSH_MEDIA_DIR", tmp_path / "push_media")

    now_box = [_utc(18, 0)]
    channel_svc = ChannelAvailabilityService(clock=lambda: now_box[0])
    store = PushQueueStore()
    limiter = TargetRateLimiter(clock=lambda: 0.0, sleep=AsyncMock())
    dispatcher = PushDispatcher(
        store=store, channel_service=channel_svc, rate_limiter=limiter
    )
    try:
        yield now_box, channel_svc, store, limiter, dispatcher, _get_session
    finally:
        await engine.dispose()


def _make_live_monitor(
    *,
    now_box: list[datetime],
    channel_svc: ChannelAvailabilityService,
    store: PushQueueStore,
    limiter: TargetRateLimiter,
    dispatcher: PushDispatcher,
    groups: list[str] | None = None,
    users: list[str] | None = None,
    at_all: bool = True,
) -> LiveMonitor:
    cfg = Config(
        live_monitor_mapping={"777": groups if groups is not None else ["10001"]},
        live_monitor_user_mapping={"777": users or []},
        live_at_all={"777": at_all},
        use_websocket=False,
    )
    monitor = LiveMonitor(
        cfg,
        channel_service=channel_svc,
        queue_store=store,
        rate_limiter=limiter,
        dispatcher=dispatcher,
        clock=lambda: now_box[0],
        use_push_queue=True,
    )
    monitor.is_running = True
    monitor.room_states["777"] = LiveRoomState(room_id=777)
    monitor.initialized_rooms["777"] = False
    monitor._register_push_handler()
    return monitor


@pytest.mark.asyncio
async def test_scenario_1_offline_start_and_end_unnotified_emits_nothing(
    live_env,
) -> None:
    """场景 1：14:00-18:00 不可用，15:00 开播 17:00 已结束且未通知开播 -> 不补发开播也不补发下播。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    # 离线前房间为 PREPARING
    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="PREPARING",
                    start_time=None,
                    pending_notifications=json.dumps({"start_delivery_recorded": True}),
                )
            )

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    await monitor._load_persisted_states()

    send_mock = AsyncMock()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
        ),
        patch.object(lm_sender_mod, "send_group", send_mock),
    ):
        assert await monitor._initialize_room("777") is True

    send_mock.assert_not_awaited()
    assert await store.count_pending() == 0


@pytest.mark.asyncio
async def test_scenario_2_still_live_at_recovery_and_pre_release_rechecks(
    live_env,
) -> None:
    """场景 2：15:00 开播、18:00 仍在直播 -> 入队 1 条正在直播提醒（自动补发 0），放行前复核已下播/重开播则失效。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="PREPARING",
                    start_time=None,
                    pending_notifications=json.dumps({"start_delivery_recorded": True}),
                )
            )

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    await monitor._load_persisted_states()

    start_1500 = int(_utc(15, 0).timestamp())
    live_1500 = _room(status=LiveStatus.LIVE, start_ts=start_1500, title="下午杂谈")

    auto_send = AsyncMock()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(live_1500, _user())),
        ),
        patch.object(lm_sender_mod, "send_group", auto_send),
    ):
        assert await monitor._initialize_room("777") is True

    # 恢复时自动补发数必须为 0
    auto_send.assert_not_awaited()
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_type == EVENT_TYPE_LIVE_START
    assert items[0].enqueue_reason == REASON_LIVE_RECOVERY
    assert "正在直播" in items[0].summary
    item_id = items[0].id

    # 1. 放行前查询失败 -> 保留待决，不盲发
    manual_send = AsyncMock()
    with (
        patch.object(
            lm_push_handler_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(side_effect=RuntimeError("api down")),
        ),
        patch.object(lm_push_handler_mod, "send_group", manual_send),
    ):
        await dispatcher.release_items(
            [item_id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_not_awaited()
    st = await store.get_item(item_id)
    assert st is not None and st.status == QUEUE_STATUS_PENDING

    # 2. 放行前房间已经下播 -> 标记失效，不再发送开播提醒！
    with (
        patch.object(
            lm_push_handler_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
        ),
        patch.object(lm_push_handler_mod, "send_group", manual_send),
    ):
        await dispatcher.release_items(
            [item_id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_not_awaited()
    st = await store.get_item(item_id)
    assert st is not None and st.status == QUEUE_STATUS_EXPIRED


@pytest.mark.asyncio
async def test_scenario_3_partial_start_end_only_targets_confirmed_a(live_env) -> None:
    """场景 3：13:00 A 收到开播、B 未收到，离线期间下播且新增 C -> 下播待发送仅含仍订阅的 A。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    start_1300 = int(_utc(13, 0).timestamp())
    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="LIVE",
                    start_time=start_1300,
                    pending_notifications=json.dumps(
                        {
                            "session_id": f"777:{start_1300}",
                            "start_delivered_groups": ["10001"],  # 仅 A 收到
                            "start_delivered_users": [],
                            "end_delivered_groups": [],
                            "end_delivered_users": [],
                            "start_delivery_recorded": True,
                        }
                    ),
                )
            )

    # 重启后配置为 A(10001), B(10002), 新增 C(10003)
    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "10002", "10003"],
    )
    await monitor._load_persisted_states()

    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
    ):
        assert await monitor._initialize_room("777") is True

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_type == EVENT_TYPE_LIVE_END
    # 关键验收：仅包含 A(10001)，绝不包含 B(10002) 或新增的 C(10003)！
    assert [t.target_id for t in items[0].targets] == ["10001"]

    # 若人工放行时主播仍未开播 -> 仅向 A 发送下播提醒
    sent_groups: list[str] = []

    async def fake_send_group(gid, _msg, **_kwargs):
        sent_groups.append(gid)

    with (
        patch.object(
            lm_push_handler_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
        ),
        patch.object(lm_push_handler_mod, "send_group", side_effect=fake_send_group),
    ):
        await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )
    assert sent_groups == ["10001"]
    refreshed = await store.get_item(items[0].id)
    assert refreshed is not None and refreshed.status == QUEUE_STATUS_COMPLETED


@pytest.mark.asyncio
async def test_scenario_3_legacy_missing_evidence_never_blindly_sends_end(
    live_env,
) -> None:
    """旧版数据库记录缺少开播送达证据（start_delivery_recorded=False）时不得盲发下播。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="LIVE",
                    start_time=int(_utc(13, 0).timestamp()),
                    pending_notifications="{}",  # 旧版无送达台账
                )
            )

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    await monitor._load_persisted_states()

    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
    ):
        assert await monitor._initialize_room("777") is True

    assert await store.count_pending() == 0


@pytest.mark.asyncio
async def test_scenario_4_multiple_sessions_offline_keeps_only_latest_session(
    live_env,
) -> None:
    """场景 4：离线期间多次开播/下播，恢复时仅保留最新场次，旧场次提醒自动失效。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    start_1300 = int(_utc(13, 0).timestamp())
    start_1700 = int(_utc(17, 0).timestamp())

    # 先有一条 13:00 旧场次的遗留待发送记录
    old_enq = await store.enqueue(
        PushEnqueueRequest(
            platform=PLATFORM_BILIBILI,
            source_plugin=PLUGIN_LIVE_MONITOR,
            event_type=EVENT_TYPE_LIVE_START,
            source_key="777",
            source_name="测试主播",
            event_id=f"777:{start_1300}",
            event_time=_utc(13, 0),
            enqueue_reason=REASON_LIVE_RECOVERY,
            targets=[PlannedTarget("group", "10001", CHANNEL_ONEBOT)],
        )
    )
    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="LIVE",
                    start_time=start_1300,
                    pending_notifications=json.dumps(
                        {
                            "session_id": f"777:{start_1300}",
                            "start_delivered_groups": ["10001"],
                            "start_delivery_recorded": True,
                        }
                    ),
                )
            )

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    await monitor._load_persisted_states()

    # 18:00 恢复时正在进行最新场次 17:00
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(
            return_value=(
                _room(status=LiveStatus.LIVE, start_ts=start_1700, title="晚间新场"),
                _user(),
            )
        ),
    ):
        assert await monitor._initialize_room("777") is True

    old_item = await store.get_item(old_enq.item_id)
    assert old_item is not None and old_item.status == QUEUE_STATUS_EXPIRED

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_id == f"777:{start_1700}"


@pytest.mark.asyncio
async def test_scenario_5_post_recovery_live_start_and_ws_poll_dedup(live_env) -> None:
    """场景 5：18:01 新开播正常自动推送；WS 与轮询并发观察同一场次最多产出一份且不重发。"""
    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    monitor.initialized_rooms["777"] = True
    monitor.room_states["777"].has_persisted_state = True
    monitor.room_states["777"].previous_status = LiveStatus.PREPARING
    monitor.room_states["777"].start_delivery_recorded = True

    start_1801 = int(_utc(18, 1).timestamp())
    live_1801 = _room(status=LiveStatus.LIVE, start_ts=start_1801, title="18点01新开播")

    sent_groups: list[str] = []

    async def fake_send_group(gid, _msg, **_kwargs):
        await asyncio.sleep(0.01)
        sent_groups.append(gid)

    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(live_1801, _user())),
        ),
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        # WebSocket 与轮询并发触发同一场 18:01 开播
        await asyncio.gather(
            monitor._handle_live_signal("777"),
            monitor._check_room_status("777"),
        )

    assert sent_groups == ["10001"]
    assert monitor.room_states["777"].start_delivered_groups == ["10001"]
    assert await store.count_pending() == 0
    records, rec_total = await dispatcher.list_records(trigger_mode=TRIGGER_MODE_AUTO)
    assert rec_total == 1
    assert records[0][0].event_id == f"777:{start_1801}"


@pytest.mark.asyncio
async def test_recovery_query_failure_is_traceable_and_does_not_block_new_session(
    live_env,
) -> None:
    """恢复时状态查询失败保留可追踪状态、不盲发；恢复正常后新场次不受阻塞。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 1)

    async with get_session() as session:
        async with session.begin():
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="PREPARING",
                    start_time=None,
                    pending_notifications=json.dumps({"start_delivery_recorded": True}),
                )
            )

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    await monitor._load_persisted_states()

    # 1. API 失败 -> 记录可追踪状态，不盲发，不初始化完成
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(None, None)),
    ):
        assert await monitor._initialize_room("777") is False
    assert monitor.room_states["777"].recovery_status is not None
    assert monitor.initialized_rooms["777"] is False
    assert await store.count_pending() == 0

    # 2. 随后 API 恢复，且 18:01 正在进行恢复后新开播 -> 清除失败记录并正常自动推送！
    now_box[0] = _utc(18, 2)
    start_1801 = int(_utc(18, 1).timestamp())
    sent_groups: list[str] = []

    async def fake_send_group(gid, _msg, **_kwargs):
        sent_groups.append(gid)

    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(
                return_value=(
                    _room(status=LiveStatus.LIVE, start_ts=start_1801),
                    _user(),
                )
            ),
        ),
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        assert await monitor._check_room_status("777") is True

    assert monitor.room_states["777"].recovery_status is None
    assert monitor.initialized_rooms["777"] is True
    assert sent_groups == ["10001"]
    assert await store.count_pending() == 0


@pytest.mark.asyncio
async def test_first_time_subscription_establishes_baseline_only(live_env) -> None:
    """首次订阅房间（无历史 DB 记录）仅建基准，即使当前直播中也不推送、不入队。"""
    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    assert monitor.room_states["777"].has_persisted_state is False

    send_mock = AsyncMock()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(
                return_value=(
                    _room(
                        status=LiveStatus.LIVE, start_ts=int(_utc(15, 0).timestamp())
                    ),
                    _user(),
                )
            ),
        ),
        patch.object(lm_sender_mod, "send_group", send_mock),
    ):
        assert await monitor._initialize_room("777") is True

    send_mock.assert_not_awaited()
    assert await store.count_pending() == 0
    assert monitor.initialized_rooms["777"] is True


@pytest.mark.asyncio
async def test_live_end_with_pending_start_and_offline_channel_never_reenqueues_start(
    live_env,
) -> None:
    """通道离线且存在未完成的 pending_start 时，关播不得重新入队已结束场次的开播提醒。"""
    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(17, 10), still_connected=False
    )
    now_box[0] = _utc(17, 30)

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    start_ts = int(_utc(17, 0).timestamp())
    state = monitor.room_states["777"]
    monitor.initialized_rooms["777"] = True
    state.has_persisted_state = True
    state.previous_status = LiveStatus.LIVE
    state.start_time = start_ts
    state.session_id = f"777:{start_ts}"
    state.room_info = _room(status=LiveStatus.LIVE, start_ts=start_ts)
    state.last_live_room_info = state.room_info
    state.user_info = _user()
    state.last_live_user_info = _user()
    state.pending_start = True
    state.pending_start_groups = ["10001"]
    state.start_delivery_recorded = True
    state.start_delivered_groups = []

    # 预先放入一条该场次的待发送开播提醒
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="live_monitor",
            event_type=EVENT_TYPE_LIVE_START,
            source_key="777",
            event_id=f"777:{start_ts}",
            event_time=_utc(17, 0),
            enqueue_reason=REASON_LIVE_RECOVERY,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    assert await store.count_pending() == 1

    send_mock = AsyncMock()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(
                return_value=(_room(status=LiveStatus.PREPARING, start_ts=0), _user())
            ),
        ),
        patch.object(lm_sender_mod, "send_group", send_mock),
    ):
        await monitor._check_room_status("777")

    send_mock.assert_not_awaited()
    assert state.pending_start is False
    assert await store.count_pending() == 0
    expired_items, exp_total = await store.list_items(
        status=QUEUE_STATUS_EXPIRED, event_types=[EVENT_TYPE_LIVE_START]
    )
    assert exp_total == 1 and expired_items[0].event_id == f"777:{start_ts}"


@pytest.mark.asyncio
async def test_restart_preserves_live_end_no_false_baseline_requeue_rollback_and_concurrency(
    live_env,
) -> None:
    """覆盖：首次直播基准重启不误入队、二次重启不误删有效 live_end、事务回滚内存及并发恢复去重。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 1)

    # Part A: 首次订阅时直播中建立基准 -> 重启且新增群 10002 时，同场次且无 pending_start 不得误入队！
    start_1500 = int(_utc(15, 0).timestamp())
    live_1500 = _room(status=LiveStatus.LIVE, start_ts=start_1500, title="首订直播")
    m1 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(live_1500, _user())),
    ):
        assert await m1._initialize_room("777") is True
    assert await store.count_pending() == 0

    m2 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "10002"],
    )
    await m2._load_persisted_states()
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(live_1500, _user())),
    ):
        assert await m2._initialize_room("777") is True
    assert await store.count_pending() == 0

    # Part B & C & D: 10001 已确认收到开播 -> 离线关播。
    # 先模拟首次恢复 persist 失败 -> 内存回滚且 initialized_rooms 保持 False；
    # 再并发调用两次 _initialize_room -> 仅入队 1 条 live_end；
    # 随后模拟二次重启 -> 合法的待发送 live_end 仍被保留！
    from sqlalchemy import delete as sa_delete

    async with get_session() as session:
        async with session.begin():
            await session.execute(sa_delete(LiveMonitorState))
            session.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="LIVE",
                    start_time=start_1500,
                    pending_notifications=json.dumps(
                        {
                            "session_id": f"777:{start_1500}",
                            "start_delivered_groups": ["10001"],
                            "start_delivered_users": [],
                            "end_delivered_groups": [],
                            "end_delivered_users": [],
                            "start_delivery_recorded": True,
                        }
                    ),
                )
            )

    m3 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    await m3._load_persisted_states()
    orig_persist = m3._state_store.persist

    async def fail_on_session_persist(*args, **kwargs):
        if kwargs.get("session") is not None:
            raise RuntimeError("db commit failed")
        return await orig_persist(*args, **kwargs)

    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
        ),
        patch.object(m3._state_store, "persist", side_effect=fail_on_session_persist),
    ):
        assert await m3._initialize_room("777") is False
    # 事务失败后内存状态完整回滚，initialized_rooms 仍为 False
    assert m3.initialized_rooms["777"] is False
    assert m3.room_states["777"].previous_status == LiveStatus.LIVE
    assert await store.count_pending() == 0

    # 并发触发两次 _initialize_room -> 锁内二次检查防止重入，成功产出 1 条 live_end
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
    ):
        res_a, res_b = await asyncio.gather(
            m3._initialize_room("777"), m3._initialize_room("777")
        )
    assert res_a is True and res_b is True
    assert await store.count_pending() == 1
    items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert items[0].event_type == EVENT_TYPE_LIVE_END
    assert items[0].event_id == f"777:{start_1500}"

    # 二次重启（管理员尚未放行该 live_end）：再次恢复不得误将该 live_end 标为 expired！
    m4 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    await m4._load_persisted_states()
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(_room(status=LiveStatus.PREPARING), _user())),
    ):
        assert await m4._initialize_room("777") is True
    assert await store.count_pending() == 1
    still = await store.get_item(items[0].id)
    assert still is not None and still.status == QUEUE_STATUS_PENDING


@pytest.mark.asyncio
async def test_live_manual_release_and_online_delivery_no_abba_deadlock(
    live_env,
) -> None:
    """人工放行持有 TargetRateLimiter 时并发在线推送持有房间锁，不得发生 AB-BA 死锁。"""
    from plugins.live_monitor import push_handler as lm_handler_mod
    from plugins.live_monitor import sender as lm_sender_mod

    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)
    start_ts = int(_utc(17, 0).timestamp())

    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    monitor.initialized_rooms["777"] = True
    state = monitor.room_states["777"]
    state.previous_status = LiveStatus.LIVE
    state.begin_session(start_ts)
    await monitor._persist_state("777")

    req = lm_handler_mod.build_live_enqueue_request(
        room_id="777",
        status="start",
        session_id=f"777:{start_ts}",
        start_time=start_ts,
        streamer_name="主播",
        room_info=_room(status=LiveStatus.LIVE, start_ts=start_ts),
        user_info=_user(),
        enqueue_reason="live_recovery",
        targets=[PlannedTarget(target_type="group", target_id="10001")],
        event_time=_utc(17, 0),
        event_time_reliable=True,
        observed_at=_utc(18, 0),
        at_all_configured=False,
    )
    enq = await store.enqueue(req)

    manual_in_flight = asyncio.Event()
    online_waiting_limiter = asyncio.Event()

    async def slow_manual_send(*_args, **_kwargs):
        manual_in_flight.set()
        await asyncio.wait_for(online_waiting_limiter.wait(), timeout=2.0)

    async def online_task():
        await asyncio.wait_for(manual_in_flight.wait(), timeout=2.0)
        async with monitor._delivery._lock_for("777"):
            online_waiting_limiter.set()
            # Acquires same target's rate limiter while holding room lock!
            async with limiter.acquire_slot(
                CHANNEL_ONEBOT,
                "group",
                "10001",
                mode="auto",
                interval_seconds=0.0,
            ) as lease:
                lease.mark_sent()

    with (
        patch.object(
            lm_handler_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(
                return_value=(_room(status=LiveStatus.LIVE, start_ts=start_ts), _user())
            ),
        ),
        patch.object(lm_handler_mod, "send_group", side_effect=slow_manual_send),
        patch.object(lm_sender_mod, "send_group", AsyncMock()),
    ):
        await asyncio.wait_for(
            asyncio.gather(
                dispatcher.release_items(
                    [enq.item_id],
                    actor="admin",
                    interval_seconds=1,
                    wait_for_completion=True,
                ),
                online_task(),
            ),
            timeout=3.0,
        )

    done = await store.get_item(enq.item_id)
    assert done is not None and done.status == QUEUE_STATUS_COMPLETED
    assert "10001" in monitor.room_states["777"].start_delivered_groups


@pytest.mark.asyncio
async def test_live_fallback_sender_zero_start_session_and_enqueue_failure_retention(
    live_env,
) -> None:
    """回退处理器透传 include_room_info/templates；新场次 start_time=0 不串旧场次；入队失败保留离线目标。"""
    from plugins.live_monitor import sender as lm_sender_mod
    from plugins.live_monitor.config import Config
    from plugins.live_monitor.push_handler import LivePushHandler
    from shared.config.message_templates import LiveMessageTemplates

    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    # 1. LivePushHandler(None)._active_sender() preserves include_room_info & templates.
    custom_tpl = LiveMessageTemplates(start="自定义开播:{streamer_name}")
    cfg = Config(include_room_info=False, message_templates=custom_tpl)
    with patch.object(Config, "from_service", return_value=cfg):
        sender = LivePushHandler(None)._active_sender()
    assert sender.include_room_info is False
    assert sender.templates.start == "自定义开播:{streamer_name}"

    # 2. Recovery seeing new LIVE session with live_start_time=0 must NOT leak previous session_id/start_time.
    old_start = int(_utc(12, 0).timestamp())
    monitor = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    st = monitor.room_states["777"]
    st.previous_status = LiveStatus.PREPARING
    st.start_time = old_start
    st.session_id = f"777:{old_start}"
    await monitor._persist_state("777")

    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(_room(status=LiveStatus.LIVE, start_ts=0), _user())),
    ):
        assert await monitor._initialize_room("777") is True
    assert monitor.room_states["777"].start_time == 0
    assert monitor.room_states["777"].session_id != f"777:{old_start}"

    # 3. deliver_start preserves offline queued_pairs when _enqueue_live_targets fails transiently.
    m2 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_OFF"],
    )
    m2.initialized_rooms["777"] = True
    s2 = m2.room_states["777"]
    s2.previous_status = LiveStatus.PREPARING
    new_ts = int(_utc(18, 4).timestamp())
    s2.begin_session(new_ts)
    with (
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", AsyncMock()),
        patch.object(
            m2._delivery,
            "_enqueue_live_targets",
            AsyncMock(side_effect=RuntimeError("db blip")),
        ),
    ):
        ok = await m2._delivery.deliver_start(
            "777",
            s2,
            room_info=_room(status=LiveStatus.LIVE, start_ts=new_ts),
            user_info=_user(),
        )
    assert ok is False
    assert s2.pending_start is True
    assert "OPENID_OFF" in s2.pending_start_groups
    assert "10001" not in s2.pending_start_groups


@pytest.mark.asyncio
async def test_round4_zero_start_session_isolation_end_observed_at_and_send_exc_preserve(
    live_env,
) -> None:
    """Round-4 regressions:
    1) Consecutive live sessions with live_start_time=0 get distinct session_ids.
    2) deliver_end anchors end_observed_at and queues stale end after channel reconnect.
    3) _send_notification exception in deliver_start/deliver_end preserves offline queued_pairs.
    4) record_manual_delivery persists start ledger atomically under persist lock.
    """
    from nonebot.adapters.onebot.v11 import Message

    from shared.notify.delivery import PendingDelivery

    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    now_box[0] = _utc(18, 0)
    await channel_svc.record_channel_disconnected(CHANNEL_ONEBOT, at=_utc(14, 0))
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))

    # 1. Two consecutive live sessions with live_start_time=0 must not collide.
    s = LiveRoomState(room_id=777)
    sid1 = s.begin_session(0)
    s.record_start_delivered("group", "10001")
    sid2 = s.begin_session(0)
    assert sid1 != sid2
    assert sid1.startswith("777:0:") and sid2.startswith("777:0:")
    assert s.start_delivered_groups == []

    # 2. deliver_end anchors end_observed_at; after disconnect+reconnect, end queues instead of auto-sending.
    m_end = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
    )
    m_end.initialized_rooms["777"] = True
    se = m_end.room_states["777"]
    se.begin_session(int(_utc(17, 0).timestamp()))
    se.record_start_delivered("group", "10001")
    se.previous_status = LiveStatus.PREPARING
    se.pending_end = True
    se.pending_end_groups = ["10001"]
    # Simulate first observed end at 18:05 while channel was briefly online,
    # then channel disconnects at 18:06 and recovers at 18:10.
    se.end_observed_at = int(_utc(18, 5).timestamp())
    await channel_svc.record_channel_disconnected(CHANNEL_ONEBOT, at=_utc(18, 6))
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 10))
    now_box[0] = _utc(18, 11)
    send_mock = AsyncMock()
    with (
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", send_mock),
    ):
        ok = await m_end._delivery.deliver_end(
            "777",
            se,
            room_info=_room(status=LiveStatus.PREPARING),
            user_info=_user(),
        )
    assert ok is True
    assert send_mock.await_count == 0
    end_items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert any(it.event_type == EVENT_TYPE_LIVE_END for it in end_items)

    # 3. _send_notification exception preserves offline queued_pairs on pending_start_delivery.
    m_exc = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_OFF"],
    )
    m_exc.initialized_rooms["777"] = True
    sx = m_exc.room_states["777"]
    sx.begin_session(int(_utc(18, 12).timestamp()))
    sx.pending_start = True
    sx.pending_start_delivery = PendingDelivery(
        message=Message("live start"),
        groups=["10001"],
        users=[],
    )
    with patch.object(
        m_exc._delivery,
        "_send_notification",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await m_exc._delivery.deliver_start(
                "777",
                sx,
                room_info=_room(
                    status=LiveStatus.LIVE,
                    start_ts=int(_utc(18, 12).timestamp()),
                ),
                user_info=_user(),
            )
    assert "OPENID_OFF" in sx.pending_start_delivery.groups

    # 4. record_manual_delivery persists start ledger atomically under persist lock.
    await m_exc.record_manual_delivery(
        "777",
        event_type=EVENT_TYPE_LIVE_START,
        event_id=sx.session_id,
        target_type="group",
        target_id="OPENID_OFF",
    )
    assert "OPENID_OFF" in sx.start_delivered_groups
    reloaded = LiveRoomState(room_id=777)
    await m_exc._state_store.load({"777": reloaded}, ["777"])
    assert "OPENID_OFF" in reloaded.start_delivered_groups


@pytest.mark.asyncio
async def test_round5_cancel_restore_finish_rollback_and_zero_start_online_transition(
    live_env,
) -> None:
    """Round-5 regressions:
    1) CancelledError during _enqueue_live_targets preserves offline queued_pairs on pending_start_delivery.
    2) _finish() rolls back end_observed_at when _persist() fails.
    3) Online PREPARING->LIVE with live_start_time=0 uses synthetic session_id & payload start_time=0
       so validate_before_release does not falsely expire when Bilibili later supplies real start_time.
    """
    from plugins.live_monitor.push_handler import LivePushHandler
    from shared.push import CHANNEL_OFFICIAL_QQ

    now_box, channel_svc, store, limiter, dispatcher, _ = live_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    # 1. CancelledError during _enqueue_live_targets restores OPENID_OFF onto pending_start_delivery.
    m1 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_OFF"],
    )
    m1.initialized_rooms["777"] = True
    s1 = m1.room_states["777"]
    ts_live = int(_utc(18, 5).timestamp())
    s1.begin_session(ts_live)
    with (
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", AsyncMock()),
        patch.object(
            m1._delivery,
            "_enqueue_live_targets",
            AsyncMock(side_effect=asyncio.CancelledError()),
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await m1._delivery.deliver_start(
                "777",
                s1,
                room_info=_room(status=LiveStatus.LIVE, start_ts=ts_live),
                user_info=_user(),
            )
    assert s1.pending_start_delivery is not None
    assert "OPENID_OFF" in s1.pending_start_delivery.groups

    # 2. _finish() restores end_observed_at on _persist() failure.
    s1.pending_end = True
    s1.pending_end_groups = ["10001"]
    s1.end_observed_at = int(_utc(18, 4).timestamp())
    with patch.object(
        m1._delivery, "_persist", AsyncMock(side_effect=RuntimeError("db down"))
    ):
        with pytest.raises(RuntimeError, match="db down"):
            await m1._delivery._finish("777", s1, "end")
    assert s1.end_observed_at == int(_utc(18, 4).timestamp())
    assert s1.pending_end is True

    # 3. Online PREPARING -> LIVE with live_start_time=0 assigns synthetic session_id and payload start_time=0.
    await channel_svc.record_channel_disconnected(CHANNEL_OFFICIAL_QQ, at=_utc(14, 0))
    await channel_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 0))
    now_box[0] = _utc(18, 6)
    m3 = _make_live_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["OPENID_REC"],
    )
    m3.initialized_rooms["777"] = True
    s3 = m3.room_states["777"]
    s3.previous_status = LiveStatus.PREPARING
    zero_room = _room(status=LiveStatus.LIVE, start_ts=0)
    send_mock = AsyncMock()
    with (
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", send_mock),
    ):
        await m3._delivery.deliver_observed_live_start(
            "777",
            s3,
            room_info=zero_room,
            user_info=_user(),
            prefetched=None,
            observed_status=LiveStatus.LIVE,
            start_time=int(_utc(18, 6).timestamp()),
            confirm_observed_status=m3._confirm_observed_status,
            retry_pending=m3._delivery.retry_pending_unlocked,
        )
    # Must NOT auto-send when authoritative live_start_time == 0; must enqueue with synthetic session_id.
    assert send_mock.await_count == 0
    assert s3.session_id.startswith("777:0:")
    items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    queued = next(it for it in items if it.event_id == s3.session_id)
    assert queued.event_time_reliable is False
    assert json.loads(queued.payload_json or "{}").get("start_time") == 0

    # Manual release validation succeeds even when Bilibili later supplies the real live_start_time.
    handler = LivePushHandler(m3)
    real_start = int(_utc(17, 50).timestamp())
    with patch.object(
        lm_push_handler_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(
            return_value=(_room(status=LiveStatus.LIVE, start_ts=real_start), _user())
        ),
    ):
        val = await handler.validate_before_release(queued)
    assert val.status == "valid"


async def test_switch_session_without_end_signal(live_env):
    now, svc, store, limiter, d, _ = live_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10))
    now[0] = _utc(18, 2)
    m = _make_live_monitor(
        now_box=now, channel_svc=svc, store=store, limiter=limiter, dispatcher=d
    )
    m.initialized_rooms["777"] = True
    s = m.room_states["777"]
    s.has_persisted_state = True
    s.previous_status = LiveStatus.LIVE
    s.start_time = int(_utc(16, 0).timestamp())
    s.begin_session(s.start_time)
    s.record_start_delivered("group", "10001")
    s.room_info = _room(status=LiveStatus.LIVE, start_ts=s.start_time)
    s.last_live_room_info = s.room_info
    new_start = int(_utc(18, 1).timestamp())
    room = _room(status=LiveStatus.LIVE, start_ts=new_start)
    send = AsyncMock()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(room, _user())),
        ),
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", send),
    ):
        await asyncio.gather(m._check_room_status("777"), m._handle_live_signal("777"))

    assert (s.session_id, send.await_count) == (f"777:{new_start}", 1)


async def test_recovery_new_live_doesnt_resume_old_progress(live_env):
    from nonebot.adapters.onebot.v11.message import Message, MessageSegment

    from shared.notify.delivery import PendingDelivery

    now, svc, store, limiter, d, _ = live_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    m = _make_live_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=d,
        groups=["OPENID_G1"],
        at_all=False,
    )
    s = m.room_states["777"]
    s.has_persisted_state = True
    s.previous_status = LiveStatus.LIVE
    s.start_time = int(_utc(13).timestamp())
    s.begin_session(s.start_time)
    s.pending_start = True
    s.pending_start_groups = ["OPENID_G1"]
    s.pending_start_delivery = PendingDelivery(
        Message("上场内容") + MessageSegment.image("https://example.org/old.png"),
        ["OPENID_G1"],
        [],
        False,
        group_starts={"OPENID_G1": 1},
    )
    new_start = int(_utc(17).timestamp())
    room = _room(status=LiveStatus.LIVE, start_ts=new_start)
    with patch.object(
        lm_mod.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(room, _user())),
    ):
        assert await m._initialize_room("777")
    items, n = await store.list_items()
    assert n == 1
    assert items[0].event_id == f"777:{new_start}"
    assert items[0].targets[0].part_progress == 0

    assert not items[0].targets[0].had_at_all_prefix


async def test_live_start_reconnect_while_waiting(live_env):
    from test_push_dispatcher import _VirtualClock

    now, svc, store, _, dispatcher, _ = live_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(12))
    now[0] = _utc(18, 2)
    clock = _VirtualClock()
    limiter = TargetRateLimiter(clock=clock, sleep=clock.sleep)
    m = _make_live_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    m.initialized_rooms["777"] = True
    room = _room(status=LiveStatus.LIVE, start_ts=int(_utc(18, 1).timestamp()))
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "10001", mode="manual"
    ) as lease:
        lease.mark_sent()
    with (
        patch.object(
            lm_mod.api_manager,
            "get_room_and_user_info",
            AsyncMock(return_value=(room, _user())),
        ),
        patch.object(lm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(lm_sender_mod, "send_group", AsyncMock()) as send,
    ):
        task = asyncio.create_task(m._check_room_status("777"))
        await clock.wait_for_sleepers()
        await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
        await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 2))
        await clock.drive_until(task)
        send.assert_not_awaited()
    assert await store.count_pending() == 1


def test_already_live_ignores_zero_and_stale_start_times():
    state = LiveRoomState(room_id=777, start_time=100, previous_status=LiveStatus.LIVE)
    for start in [0, 99, 100]:
        assert not state.detect_status_change(
            _room(status=LiveStatus.LIVE, start_ts=start)
        )[0]
