"""Tests for PR 7 (#463): Bilibili pinned dynamic change merging and pre-release re-check."""

from __future__ import annotations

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

from plugins.dynamic_monitor import dynamic_monitor as dm_mod  # noqa: E402
from plugins.dynamic_monitor import push_handler as dm_push_handler_mod  # noqa: E402
from plugins.dynamic_monitor import state_store as dm_state_mod  # noqa: E402
from plugins.dynamic_monitor.config import Config  # noqa: E402
from plugins.dynamic_monitor.dynamic_monitor import DynamicMonitor  # noqa: E402
from plugins.dynamic_monitor.sender import DynamicSender  # noqa: E402
from shared.db.models import Model  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_PINNED,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    QUEUE_STATUS_PENDING,
    REASON_PINNED_CHANGE_BACKLOG,
    ChannelAvailabilityService,
    PushDispatcher,
    PushQueueStore,
    TargetRateLimiter,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import dispatcher as dispatcher_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402
from utils.bilibili_api.dynamic_api import DynamicFetcher  # noqa: E402
from utils.bilibili_api.dynamic_models import DynamicItem  # noqa: E402


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)


def _dyn(
    dyn_id: int,
    *,
    ts: datetime,
    is_pinned: bool = False,
    body: str = "动态内容",
) -> DynamicItem:
    return DynamicItem(
        dynamic_id=dyn_id,
        uid=1001,
        name="测试UP",
        timestamp=int(ts.timestamp()),
        dynamic_type=4,
        body_text=body,
        is_pinned=is_pinned,
    )


@pytest.fixture
async def pinned_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "pinned_push_test.db"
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
    monkeypatch.setattr(dm_mod, "get_session", _get_session)
    monkeypatch.setattr(dm_state_mod, "get_session", _get_session)
    monkeypatch.setattr("shared.push.media.PUSH_MEDIA_DIR", tmp_path / "push_media")

    now_box = [_utc(2026, 6, 1, 18, 0)]
    channel_svc = ChannelAvailabilityService(clock=lambda: now_box[0])
    store = PushQueueStore()
    limiter = TargetRateLimiter(clock=lambda: 0.0, sleep=AsyncMock())
    dispatcher = PushDispatcher(
        store=store, channel_service=channel_svc, rate_limiter=limiter
    )
    try:
        yield now_box, channel_svc, store, limiter, dispatcher
    finally:
        await engine.dispose()


def _make_monitor(
    *,
    now_box: list[datetime],
    channel_svc: ChannelAvailabilityService,
    store: PushQueueStore,
    limiter: TargetRateLimiter,
    dispatcher: PushDispatcher,
    pinned_id: int | None = 100,
    last_id: int = 200,
    initialized: bool = True,
    timeout_minutes: int = 0,
) -> DynamicMonitor:
    cfg = Config(
        dynamic_monitor_mapping={"1001": ["20001"]},
        dynamic_monitor_user_mapping={},
        dynamic_at_all={"1001": True},
        enable_screenshot=False,
        online_push_timeout_minutes=timeout_minutes,
    )
    monitor = DynamicMonitor(
        cfg,
        channel_service=channel_svc,
        queue_store=store,
        rate_limiter=limiter,
        dispatcher=dispatcher,
        clock=lambda: now_box[0],
    )
    monitor.is_running = True
    monitor.initialized_uids["1001"] = initialized
    monitor.last_dynamic_ids["1001"] = last_id
    monitor.pinned_dynamic_ids["1001"] = pinned_id
    monitor._check_generation["1001"] = 0
    monitor.fetcher = MagicMock(spec=DynamicFetcher)
    monitor.fetcher.resolve_user_name = AsyncMock(return_value="测试UP")
    monitor.sender = DynamicSender()
    monitor._register_push_handler()
    return monitor


@pytest.mark.asyncio
async def test_offline_pinned_a_to_b_to_c_keeps_only_c_and_no_duplicates(
    pinned_env,
) -> None:
    """离线前置顶 A，离线期间 A->B->C：恢复后仅 C 待决，自动补发为 0，重复轮询不重复创建。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 13, 50), still_connected=False
    )
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 1)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,  # A
        last_id=500,
    )
    # C 是两个月前的旧动态，但在离线期间被置顶
    dyn_c = _dyn(300, ts=_utc(2026, 4, 1, 10, 0), is_pinned=True, body="老动态被置顶")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_c], 300))

    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    # 自动补发数为 0，仅有一条 C 的置顶待发送提醒
    auto_send.assert_not_awaited()
    assert monitor.pinned_dynamic_ids["1001"] == 300
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_type == EVENT_TYPE_PINNED
    assert items[0].event_id == "300"
    assert items[0].enqueue_reason == REASON_PINNED_CHANGE_BACKLOG
    # 区分动态发布时间（4月1日）与置顶观察时间（6月1日 18:01）
    assert items[0].event_time.month == 4
    assert items[0].observed_at.month == 6
    payload = json.loads(items[0].payload_json)
    assert payload["previous_pinned_id"] == 100

    # 重复轮询不反复创建同一次置顶提醒
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    auto_send.assert_not_awaited()
    assert await store.count_pending() == 1


@pytest.mark.asyncio
async def test_pre_release_recheck_handles_unpinned_replaced_unverifiable_and_valid(
    pinned_env,
) -> None:
    """放行前复核：取消或被替换则标记失效不发送；复核失败保留待决不盲发；仍一致则发送。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 1)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    dyn_c = _dyn(300, ts=_utc(2026, 5, 1, 12, 0), is_pinned=True, body="置顶C")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_c], 300))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    item_id = items[0].id

    # 1. 复核失败（API 异常）-> 保留待决、不盲发
    monitor.fetcher.fetch_user_dynamics = AsyncMock(side_effect=RuntimeError("timeout"))
    manual_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items(
            [item_id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_not_awaited()
    st = await store.get_item(item_id)
    assert st is not None and st.status == QUEUE_STATUS_PENDING
    assert "核实" in (st.status_reason or "")

    # 2. 已取消置顶 -> 标记失效、不发送
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], None))
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items(
            [item_id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_not_awaited()
    st = await store.get_item(item_id)
    assert st is not None and st.status == QUEUE_STATUS_EXPIRED

    # 3. 另一条置顶 D 被替换为 E -> 标记失效不发送
    dyn_d = _dyn(301, ts=_utc(2026, 5, 2, 12, 0), is_pinned=True, body="置顶D")
    monitor._pin_baselines.clear()
    monitor.pinned_dynamic_ids["1001"] = 300
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_d], 301))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    items2, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    d_id = items2[0].id

    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], 302))
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items([d_id], actor="admin", wait_for_completion=True)
    manual_send.assert_not_awaited()
    st_d = await store.get_item(d_id)
    assert st_d is not None and st_d.status == QUEUE_STATUS_EXPIRED

    # 4. 置顶 E 仍为当前置顶 -> 放行成功，关闭 @全体
    dyn_e = _dyn(302, ts=_utc(2026, 5, 3, 12, 0), is_pinned=True, body="置顶E")
    monitor._pin_baselines.clear()
    monitor.pinned_dynamic_ids["1001"] = 301
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_e], 302))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    items3, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    e_id = items3[0].id

    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items([e_id], actor="admin", wait_for_completion=True)
    manual_send.assert_awaited_once()
    assert manual_send.await_args.kwargs["at_all"] is False
    st_e = await store.get_item(e_id)
    assert st_e is not None and st_e.status == QUEUE_STATUS_COMPLETED


@pytest.mark.asyncio
async def test_revert_to_original_pin_expires_pending_without_new_reminder(
    pinned_env,
) -> None:
    """原置顶 A -> 离线改为 B 入队（未发）-> 恢复为 A 时，旧提醒 B 失效且不为 A 建新提醒。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 1)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    dyn_b = _dyn(200, ts=_utc(2026, 5, 1, 12, 0), is_pinned=True, body="临时置顶B")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    assert await store.count_pending() == 1

    # 下一轮 UP 主改回原来的 A (100)，此时 B 尚未放行
    dyn_a = _dyn(100, ts=_utc(2026, 3, 1, 12, 0), is_pinned=True, body="原置顶A")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_a], 100))
    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    assert monitor.pinned_dynamic_ids["1001"] == 100
    assert await store.count_pending() == 0
    expired_items, exp_total = await store.list_items(status=QUEUE_STATUS_EXPIRED)
    assert exp_total == 1 and expired_items[0].event_id == "200"


@pytest.mark.asyncio
async def test_online_pin_of_old_dynamic_pushes_immediately(pinned_env) -> None:
    """持续在线已核实基准后，UP 主置顶旧动态属于在线实时置顶变更，不受原动态旧时间拦截。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 10, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 0)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
        timeout_minutes=60,
    )
    # 18:00 首次在线轮询核实当前置顶仍为 100
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], 100))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()

    # 18:05 在线期间 UP 主置顶了一条两个月前的旧动态 350
    now_box[0] = _utc(2026, 6, 1, 18, 5)
    old_dyn = _dyn(350, ts=_utc(2026, 4, 1, 10, 0), is_pinned=True, body="两月前动态")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([old_dyn], 350))
    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_awaited_once()
    assert monitor.pinned_dynamic_ids["1001"] == 350
    assert await store.count_pending() == 0


@pytest.mark.asyncio
async def test_same_dynamic_normal_and_pinned_records_stay_independent(
    pinned_env,
) -> None:
    """沿用 #152：同一动态的普通发布与置顶变更各自独立，忽略/放行其一不影响另一条。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 13, 50), still_connected=False
    )
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 1)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=400,
    )
    # 离线期间新发动态 500 且同时置顶 500
    dyn_500 = _dyn(500, ts=_utc(2026, 6, 1, 15, 0), is_pinned=True, body="新发布且置顶")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_500], 500))

    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 2
    by_type = {item.event_type: item for item in items}
    assert set(by_type.keys()) == {EVENT_TYPE_DYNAMIC, EVENT_TYPE_PINNED}

    # 忽略置顶提醒后，普通动态仍保持 pending，且可以正常人工放行
    await store.ignore_items([by_type[EVENT_TYPE_PINNED].id], actor="admin")
    pinned_after = await store.get_item(by_type[EVENT_TYPE_PINNED].id)
    normal_after = await store.get_item(by_type[EVENT_TYPE_DYNAMIC].id)
    assert pinned_after is not None and pinned_after.status == QUEUE_STATUS_IGNORED
    assert normal_after is not None and normal_after.status == QUEUE_STATUS_PENDING

    # 即使 UP 主随后取消置顶（导致旧置顶失效），也不得影响同一动态的普通发布记录！
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], None))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    normal_still = await store.get_item(by_type[EVENT_TYPE_DYNAMIC].id)
    assert normal_still is not None and normal_still.status == QUEUE_STATUS_PENDING

    manual_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items(
            [by_type[EVENT_TYPE_DYNAMIC].id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_awaited_once()
    normal_done = await store.get_item(by_type[EVENT_TYPE_DYNAMIC].id)
    assert normal_done is not None and normal_done.status == QUEUE_STATUS_COMPLETED


@pytest.mark.asyncio
async def test_failed_first_post_recovery_pinned_enqueue_still_queues_on_retry(
    pinned_env,
) -> None:
    """恢复后首次置顶入队若瞬时失败，下次轮询仍须识别为离线积压入队，不得误自动推送。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 13, 50), still_connected=False
    )
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 1)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    dyn_b = _dyn(200, ts=_utc(2026, 5, 1, 12, 0), is_pinned=True, body="离线置顶B")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))

    auto_send = AsyncMock()
    failing_enqueue = AsyncMock(side_effect=RuntimeError("transient db failure"))
    with (
        patch.object(store, "enqueue", failing_enqueue),
        patch.object(dm_push_handler_mod, "send_group", auto_send),
    ):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    # 首轮入队失败：游标未推进，核实时间也未推进，且未自动发送。
    auto_send.assert_not_awaited()
    assert monitor.pinned_dynamic_ids["1001"] == 100
    assert ("1001", CHANNEL_ONEBOT) not in monitor._pin_baselines
    assert await store.count_pending() == 0

    # 下一轮 DB 恢复正常：仍必须走离线积压入队，自动发送数量为 0！
    now_box[0] = _utc(2026, 6, 1, 18, 2)
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    assert monitor.pinned_dynamic_ids["1001"] == 200
    assert ("1001", CHANNEL_ONEBOT) in monitor._pin_baselines
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_type == EVENT_TYPE_PINNED
    assert items[0].event_id == "200"
    assert items[0].enqueue_reason == REASON_PINNED_CHANGE_BACKLOG


@pytest.mark.asyncio
async def test_multi_hop_unsent_pin_carries_original_prev_id_and_repin_starts_new_cycle(
    pinned_env,
) -> None:
    """A->B->C 沿用原置顶 A；C->B 复置顶分配新一轮 ID；最终回退到 A 时清理旧提醒且不误报 A。"""
    import json

    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 13, 50), still_connected=False
    )
    now_box[0] = _utc(2026, 6, 1, 14, 0)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    dyn_a = _dyn(100, ts=_utc(2026, 3, 1, 12, 0), is_pinned=True, body="原置顶A")
    dyn_b = _dyn(200, ts=_utc(2026, 5, 1, 12, 0), is_pinned=True, body="置顶B")
    dyn_c = _dyn(300, ts=_utc(2026, 5, 2, 12, 0), is_pinned=True, body="置顶C")

    # 1. A(100) -> B(200)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert [i.event_id for i in items] == ["200"]
    first_b_id = items[0].id
    assert json.loads(items[0].payload_json)["previous_pinned_id"] == 100

    # 2. B(200) -> C(300): B 失效，C 继承 previous_pinned_id=100（而非 200）
    now_box[0] = _utc(2026, 6, 1, 14, 10)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_c], 300))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert [i.event_id for i in items] == ["300"]
    assert json.loads(items[0].payload_json)["previous_pinned_id"] == 100

    # 3. C(300) -> B(200): 复置顶此前已 expired 的 B，必须重开 B 而不是静默丢弃！
    now_box[0] = _utc(2026, 6, 1, 14, 20)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    items, _ = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert [i.event_id for i in items] == ["200"]
    assert items[0].id != first_b_id
    assert (await store.get_item(first_b_id)).status == QUEUE_STATUS_EXPIRED
    assert json.loads(items[0].payload_json)["previous_pinned_id"] == 100

    # 4. B(200) -> A(100): 恢复为原置顶 A 且中间从未发出，B 失效且不为 A 生成新提醒！
    now_box[0] = _utc(2026, 6, 1, 14, 30)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_a], 100))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    assert await store.count_pending() == 0
    assert monitor.pinned_dynamic_ids["1001"] == 100


@pytest.mark.asyncio
async def test_online_pinned_retry_respects_online_push_timeout_across_retries(
    pinned_env,
) -> None:
    """在线置顶变更首轮瞬时失败后，后续重试须沿用首次观察时间，超时后转入待发送队列。"""
    from shared.push import REASON_ONLINE_TIMEOUT

    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 17, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 0)

    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
        timeout_minutes=10,
    )
    # 18:00 在线核实置顶基准 100
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], 100))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()

    # 18:01 在线置顶变更为 200，发送瞬时失败
    now_box[0] = _utc(2026, 6, 1, 18, 1)
    dyn_b = _dyn(200, ts=_utc(2026, 4, 1, 12, 0), is_pinned=True, body="在线置顶重试")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))

    async def delayed_failure(*args, **kwargs):
        # 在统一执行器的重试前跨过在线期限。
        now_box[0] = _utc(2026, 6, 1, 18, 15)
        raise RuntimeError("transient network error")

    failing_send = AsyncMock(side_effect=delayed_failure)
    with patch.object(dm_push_handler_mod, "send_group", failing_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    assert failing_send.await_count == 1
    assert await store.count_pending() == 1
    from shared.push.types import ensure_utc

    assert ensure_utc((await store.list_items())[0][0].observed_at) == _utc(
        2026, 6, 1, 18, 1
    )

    # 18:15（已超过 10 分钟在线时限）再次轮询 -> 不再重试发送，直接按 online_timeout 入队！
    now_box[0] = _utc(2026, 6, 1, 18, 15)
    with patch.object(dm_push_handler_mod, "send_group", failing_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    assert failing_send.await_count == 1
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].event_type == EVENT_TYPE_PINNED
    assert items[0].event_id == "200"
    assert items[0].enqueue_reason == REASON_ONLINE_TIMEOUT


@pytest.mark.asyncio
async def test_pinned_transient_failure_does_not_lose_original_prev_id_or_leak_anchor(
    pinned_env,
) -> None:
    """A->B 未发时 B->C 入队失败不得提前失效 B 导致丢失原置顶 A；切走置顶须清理旧超时锚点。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 0)
    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
        timeout_minutes=10,
    )

    # 离线恢复首轮观察到 A(100) -> B(200)，入队（未发送）
    dyn_a = _dyn(100, ts=_utc(2026, 3, 1, 10, 0), is_pinned=True, body="置顶A")
    dyn_b = _dyn(200, ts=_utc(2026, 4, 1, 10, 0), is_pinned=True, body="置顶B")
    dyn_c = _dyn(300, ts=_utc(2026, 5, 1, 10, 0), is_pinned=True, body="置顶C")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    assert await store.count_pending() == 1

    # 下一轮 B(200) -> C(300) 在线发送/入队失败 -> B 仍应保留 active 与 previous_pinned_id=100
    now_box[0] = _utc(2026, 6, 1, 18, 2)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_c], 300))
    with (
        patch.object(store, "enqueue", AsyncMock(side_effect=RuntimeError("db down"))),
        patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send,
    ):
        assert not await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
        send.assert_not_awaited()
    item_b = await store.get_by_dedupe_key("bilibili:pinned:1001:200")
    assert item_b is not None and item_b.status == QUEUE_STATUS_PENDING
    assert monitor.pinned_dynamic_ids["1001"] == 200
    assert await store.get_by_dedupe_key("bilibili:pinned:1001:300") is None
    assert json.loads(item_b.payload_json)["previous_pinned_id"] == 100

    # 随后 UP 主直接恢复为 A(100) -> 应识别为回到原置顶 A，失效 B、不发 A、并清掉 300 的超时锚点！
    now_box[0] = _utc(2026, 6, 1, 18, 3)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_a], 100))
    send_mock = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", send_mock):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    assert send_mock.await_count == 0
    assert await store.count_pending() == 0
    assert await store.get_by_dedupe_key("bilibili:pinned:1001:300") is None
    assert monitor.pinned_dynamic_ids["1001"] == 100


@pytest.mark.asyncio
async def test_pinned_mixed_channel_zero_sent_repin_preserves_original_anchor(
    pinned_env,
) -> None:
    """混合通道下 C 入库后送达失败，重新置顶 B 应有新一轮且不丢失原始锚点。"""
    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    # 离线状态：OneBot 18:00 恢复，Official QQ 始终离线
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 0)
    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    monitor.config.dynamic_monitor_mapping["1001"] = ["20001", "OPENID_OFF"]

    dyn_b = _dyn(200, ts=_utc(2026, 4, 1, 10, 0), is_pinned=True, body="置顶B")
    dyn_c = _dyn(300, ts=_utc(2026, 5, 1, 10, 0), is_pinned=True, body="置顶C")

    # Poll 1: 恢复首轮观测 A(100) -> B(200)，全部目标离线/未核实入队，游标推进为 200
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    assert monitor.pinned_dynamic_ids["1001"] == 200
    item_b = await store.get_by_dedupe_key("bilibili:pinned:1001:200")
    assert item_b is not None and item_b.status == QUEUE_STATUS_PENDING

    # Poll 2: B(200) -> C(300)，OneBot 在线尝试失败（0 目标送达），Official QQ 离线，原 B 和本轮 C 应整体切换。
    now_box[0] = _utc(2026, 6, 1, 18, 2)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_c], 300))
    with patch.object(
        dm_push_handler_mod,
        "send_group",
        AsyncMock(side_effect=RuntimeError("temp err")),
    ):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    assert monitor.pinned_dynamic_ids["1001"] == 300
    assert (await store.get_item(item_b.id)).status == QUEUE_STATUS_EXPIRED
    item_c = await store.get_by_dedupe_key("bilibili:pinned:1001:300")
    assert item_c.status == QUEUE_STATUS_PENDING
    assert json.loads(item_c.payload_json)["previous_pinned_id"] == 100
    assert {t.target_id: t.status for t in item_c.targets} == {
        "20001": "failed",
        "OPENID_OFF": "pending",
    }

    # Poll 3: UP 主切回 B(200) -> B 必须仍在待发送队列中！
    now_box[0] = _utc(2026, 6, 1, 18, 3)
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn_b], 200))
    with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send:
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
        send.assert_awaited_once()
    final_b = await store.get_by_dedupe_key("bilibili:pinned:1001:200")
    assert final_b is not None and final_b.status == QUEUE_STATUS_PENDING
    assert final_b.id != item_b.id
    assert json.loads(final_b.payload_json)["previous_pinned_id"] == 100
    assert (await store.get_item(item_c.id)).status == QUEUE_STATUS_EXPIRED
    assert await store.count_pending() == 1


@pytest.mark.asyncio
async def test_round5_pinned_migration_verified_at_partial_progress_and_reload(
    pinned_env,
) -> None:
    """Round-5 regressions:
    1) _migrate_legacy_pending_deliveries preserves IGNORED/EXPIRED pinned items when enqueued_in_cycle=True.
    2) _mark_pinned_verified stamps poll_started_at, not post-delivery wall clock.
    3) Official QQ part_progress > 0 counts as delivered and prevents silent revert suppression.
    4) readded_uids clears verified channel baselines.
    """
    from nonebot.adapters.onebot.v11 import Message

    from plugins.dynamic_monitor import push_handler as dm_handler_mod
    from shared.notify.delivery import PendingDelivery
    from shared.push import (
        CHANNEL_OFFICIAL_QQ,
        QUEUE_STATUS_IGNORED,
        TARGET_STATUS_FAILED,
        PlannedTarget,
    )

    now_box, channel_svc, store, limiter, dispatcher = pinned_env
    await channel_svc.record_channel_connected(
        CHANNEL_ONEBOT, at=_utc(2026, 6, 1, 18, 0)
    )
    now_box[0] = _utc(2026, 6, 1, 18, 0)
    monitor = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    monitor.config.dynamic_monitor_mapping["1001"] = ["20001", "OPENID_OFF"]

    # 1. Mixed-cycle pinned entry persisted with enqueued_in_cycle=True must NOT resurrect IGNORED item on restart.
    d200 = _dyn(200, ts=_utc(2026, 5, 1, 10, 0), is_pinned=True, body="置顶200")
    enq = await store.enqueue(
        dm_handler_mod.build_dynamic_enqueue_request(
            uid="1001",
            dynamic=d200,
            is_pinned=True,
            enqueue_reason="pinned_change_backlog",
            targets=[PlannedTarget(target_type="group", target_id="OPENID_OFF")],
            event_time=_utc(2026, 5, 1, 10, 0),
            event_time_reliable=True,
            observed_at=_utc(2026, 6, 1, 18, 0),
            at_all_configured=False,
            rendered_message=None,
            screenshot_enabled=False,
            previous_pinned_id=100,
        )
    )
    await store.ignore_items([enq.item_id], actor="admin")
    from shared.db.models import DynamicMonitorState

    legacy = PendingDelivery(message=Message("pin 200"), groups=["20001"], users=[])
    async with dm_mod.get_session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="1001",
                initialized=True,
                last_dynamic_id=500,
                pinned_dynamic_id=100,
                pending_deliveries=json.dumps(
                    [
                        {
                            **legacy.to_data(),
                            "dynamic_id": 200,
                            "is_pinned": True,
                            "enqueued_in_cycle": True,
                        }
                    ]
                ),
            )
        )

    # Simulate process restart loading persisted state and migrating legacy pending_deliveries.
    restarted = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=100,
        last_id=500,
    )
    restarted.config.dynamic_monitor_mapping["1001"] = ["20001", "OPENID_OFF"]
    await restarted._load_persisted_states()
    assert restarted._legacy_entries[("1001", 200, True)]["enqueued_in_cycle"]
    await restarted._migrate_legacy_pending_deliveries()
    still_ignored = await store.get_item(enq.item_id)
    assert still_ignored is not None and still_ignored.status == QUEUE_STATUS_IGNORED
    assert restarted.pinned_dynamic_ids["1001"] == 200

    # 2. poll_started_at is stamped for _mark_pinned_verified even if Official QQ recovers mid-delivery.
    now_box[0] = _utc(2026, 6, 1, 18, 0)
    m2 = _make_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        pinned_id=200,
        last_id=500,
    )
    m2.config.dynamic_monitor_mapping["1001"] = ["20001", "OPENID_OFF"]
    m2._mark_pinned_verified("1001", _utc(2026, 6, 1, 18, 0), m2._online_epochs())
    d250 = _dyn(250, ts=_utc(2026, 5, 2, 10, 0), is_pinned=True, body="置顶250")

    async def slow_send(*_args, **_kwargs):
        await channel_svc.record_channel_connected(
            CHANNEL_OFFICIAL_QQ, at=_utc(2026, 6, 1, 18, 1)
        )
        now_box[0] = _utc(2026, 6, 1, 18, 2)

    m2.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d250], 250))
    with patch.object(dm_push_handler_mod, "send_group", side_effect=slow_send):
        await m2._check_user_dynamic("1001")
        await m2._drain_pending_deliveries()
    # Verified timestamp for Official QQ must NOT exceed poll_started_at (18:00 < recovered_at 18:01).
    off_verified = m2._pin_baselines.get(("1001", CHANNEL_OFFICIAL_QQ))
    assert off_verified is None or off_verified[1] < _utc(2026, 6, 1, 18, 1)

    # 3. Official QQ target with part_progress > 0 prevents revert-to-original from suppressing notification.
    enq_part = await store.enqueue(
        dm_handler_mod.build_dynamic_enqueue_request(
            uid="1001",
            dynamic=_dyn(
                260, ts=_utc(2026, 5, 3, 10, 0), is_pinned=True, body="置顶260"
            ),
            is_pinned=True,
            enqueue_reason="pinned_change_backlog",
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_OFF",
                    status=TARGET_STATUS_FAILED,
                    part_progress=1,
                    total_parts=2,
                )
            ],
            event_time=_utc(2026, 5, 3, 10, 0),
            event_time_reliable=True,
            observed_at=_utc(2026, 6, 1, 18, 2),
            at_all_configured=False,
            rendered_message=None,
            screenshot_enabled=False,
            previous_pinned_id=250,
        )
    )
    assert enq_part.accepted
    m2.pinned_dynamic_ids["1001"] = 260
    m2._pin_baselines.clear()
    assert await m2._check_user_dynamic("1001")
    await m2._drain_pending_deliveries()
    resumed = await store.get_by_dedupe_key("bilibili:pinned:1001:250")
    assert resumed.status == QUEUE_STATUS_PENDING
    assert json.loads(resumed.payload_json)["previous_pinned_id"] == 260
    assert (await store.get_item(enq_part.item_id)).status == QUEUE_STATUS_EXPIRED

    # 4. 重新启用 UP 主后清理旧轮次在线基准。
    assert m2._pin_baselines
    m2.is_running = False
    m2.config.dynamic_monitor_mapping.clear()
    with patch.object(
        dm_mod.Config,
        "from_service",
        return_value=dm_mod.Config(dynamic_monitor_mapping={"1001": ["20001"]}),
    ):
        await m2.reload_config()
    assert not m2._pin_baselines
    assert not m2.initialized_uids["1001"]
    assert m2.pinned_dynamic_ids["1001"] is None


async def test_manual_pin_cancelled_while_waiting_for_rate_limit(pinned_env):
    from test_push_dispatcher import _VirtualClock

    now, channels, store, _, _ = pinned_env
    clock = _VirtualClock()
    limiter = TargetRateLimiter(clock=clock, sleep=clock.sleep)
    dispatcher = PushDispatcher(
        store=store, channel_service=channels, rate_limiter=limiter
    )
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    m = _make_monitor(
        now_box=now,
        channel_svc=channels,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id=500,
    )
    item = _dyn(200, ts=_utc(2026, 5, 1, 12), is_pinned=True)
    m.fetcher.fetch_user_dynamics = AsyncMock(return_value=([item], 200))
    await m._check_user_dynamic("1001")
    await m._drain_pending_deliveries()
    queued = (await store.list_items())[0][0]
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "20001", mode="manual"
    ) as slot:
        slot.mark_sent()
    with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send:
        batch = await dispatcher.release_items([queued.id])
        await clock.wait_for_sleepers()
        m.fetcher.fetch_user_dynamics.return_value = ([], None)
        await clock.drive_until(dispatcher.wait_for_batch(batch.batch_id))
        send.assert_not_awaited()
    assert (await store.get_item(queued.id)).status == QUEUE_STATUS_EXPIRED
    assert clock.now == 15
    assert m.fetcher.fetch_user_dynamics.await_count == 3


async def test_pinned_revalidation_load(pinned_env, monkeypatch):
    """十群同时复核，准备阶段与获取发送槽之后各一次请求。"""
    import asyncio

    from shared.push.execution import BatchExecution

    now, svc, store, limiter, dispatcher = pinned_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
    m = _make_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id=500,
    )
    groups = [str(10001 + i) for i in range(10)]
    m.config.dynamic_monitor_mapping["1001"] = groups
    dyn = _dyn(300, ts=_utc(2026, 5, 1, 12), is_pinned=True)
    m.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn], 300))
    assert await m._check_user_dynamic("1001")
    await m._drain_pending_deliveries()
    items, total = await store.list_items()
    assert total == 1 and len(items[0].targets) == len(groups)
    all_arrived = asyncio.Event()
    active = peak = arrivals = 0
    validate = BatchExecution._validate

    async def observe(self, item, handler):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 1 + len(groups):
            all_arrived.set()
        return await validate(self, item, handler)

    async def lookup(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if arrivals > 1:
                await all_arrived.wait()
            return [dyn], 300
        finally:
            active -= 1

    monkeypatch.setattr(BatchExecution, "_validate", observe)
    m.fetcher.fetch_user_dynamics = AsyncMock(side_effect=lookup)
    with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send:
        async with asyncio.timeout(10):
            await dispatcher.release_items([items[0].id], wait_for_completion=True)
        assert send.await_count == 10
        assert {call.args[0] for call in send.await_args_list} == set(groups)
        assert m.fetcher.fetch_user_dynamics.await_count == 2
        assert (arrivals, peak) == (11, 1)
    assert (await store.get_item(items[0].id)).status == QUEUE_STATUS_COMPLETED


@pytest.mark.parametrize("change", ["none", "replace", "expire"])
async def test_pin_revalidate_each_actual_official_part(
    pinned_env, monkeypatch, change
):
    from types import SimpleNamespace

    from shared.adapter import outbound
    from shared.push import CHANNEL_OFFICIAL_QQ

    now, svc, store, limiter, dispatcher = pinned_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=now[0])
    m = _make_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id=500,
    )
    m.config.dynamic_monitor_mapping["1001"] = ["OPENID_B"]
    m.config.enable_screenshot = True
    m._fetch_dynamic_screenshot = AsyncMock(return_value=b"picture")
    dyn = _dyn(300, ts=_utc(2026, 5, 1, 12), is_pinned=True)
    m.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dyn], 300))
    assert await m._check_user_dynamic("1001")
    item = (await store.list_items())[0][0]
    sent = []

    async def send(**kwargs):
        sent.append(kwargs["message"][0].type)
        if len(sent) == 1:
            if change == "replace":
                m.fetcher.fetch_user_dynamics.return_value = ([], 301)
            if change == "expire":
                await store.expire_item(item.id, reason="superseded")

    monkeypatch.setattr(
        outbound, "iter_official_bots", lambda: [SimpleNamespace(send_to_group=send)]
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    await dispatcher.release_items([item.id], wait_for_completion=True)
    saved = await store.get_item(item.id)
    if change == "none":
        assert sent[:2] == ["text", "file_image"]
        assert saved.status == QUEUE_STATUS_COMPLETED
    else:
        assert sent == ["text"]
        assert saved.status == QUEUE_STATUS_EXPIRED
        assert saved.targets[0].part_progress == 1
        assert saved.targets[0].in_flight_part is None


async def test_pin_changed_during_overlapping_poll_rejects_late_old_check(pinned_env):
    import asyncio

    now, svc, store, limiter, dispatcher = pinned_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
    m = _make_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id=500,
    )
    b = _dyn(200, ts=_utc(2026, 5, 1, 12), is_pinned=True)
    c = _dyn(300, ts=_utc(2026, 5, 2, 12), is_pinned=True)
    m.fetcher.fetch_user_dynamics = AsyncMock(return_value=([b], 200))
    assert await m._check_user_dynamic("1001")
    old = (await store.list_items())[0][0]
    started = asyncio.Event()
    finish = asyncio.Event()

    async def stale_lookup(*args, **kwargs):
        started.set()
        await finish.wait()
        return [b], 200

    m.fetcher.fetch_user_dynamics = AsyncMock(side_effect=stale_lookup)
    with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send:
        async with asyncio.timeout(10):
            batch = await dispatcher.release_items([old.id])
            await started.wait()
            await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
            await svc.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
            m.fetcher.fetch_user_dynamics = AsyncMock(return_value=([c], 300))
            assert await m._check_user_dynamic("1001")
            assert (await store.get_item(old.id)).status == QUEUE_STATUS_EXPIRED
            finish.set()
            await dispatcher.wait_for_batch(batch.batch_id)
            await m._drain_pending_deliveries()
        send.assert_not_awaited()
    assert [x.event_id for x in (await store.list_items())[0]] == ["300"]
