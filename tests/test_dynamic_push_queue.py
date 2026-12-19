"""Tests for PR 5 (#461): Bilibili dynamic & new video unified push queue integration."""

from __future__ import annotations

import base64
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nonebot.adapters.onebot.v11.message import Message, MessageSegment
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
from shared.db.models import DynamicMonitorState, Model  # noqa: E402
from shared.notify.delivery import PendingDelivery  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_DEFERRED,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_PENDING,
    REASON_LEGACY_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    TRIGGER_MODE_AUTO,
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


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, 1, hour, minute, 0, tzinfo=timezone.utc)


def _dyn(
    dyn_id: int,
    *,
    uid: int = 1001,
    ts: datetime,
    dyn_type: int = 4,
    title: str = "",
    body: str = "正文内容",
    reliable: bool = True,
) -> DynamicItem:
    item = DynamicItem(
        dynamic_id=dyn_id,
        uid=uid,
        name="测试UP",
        timestamp=int(ts.timestamp()),
        dynamic_type=dyn_type,
        title=title,
        body_text=body,
        timestamp_reliable=reliable,
    )
    if dyn_type == 8:
        item.url = f"https://www.bilibili.com/video/BV1test{dyn_id}"
    return item


@pytest.fixture
async def push_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "dynamic_push_test.db"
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
    monkeypatch.setattr(
        "shared.notify.pending_media.PENDING_MEDIA_DIR", tmp_path / "pending_media"
    )
    monkeypatch.setattr("shared.notify.pending_media._last_prune", 0.0)

    now_box = [_utc(18, 0)]
    channel_svc = ChannelAvailabilityService(clock=lambda: now_box[0])
    store = PushQueueStore()
    limiter = TargetRateLimiter(clock=lambda: 0.0, sleep=AsyncMock())
    dispatcher = PushDispatcher(
        store=store,
        channel_service=channel_svc,
        rate_limiter=limiter,
    )
    try:
        yield now_box, channel_svc, store, limiter, dispatcher, _get_session
    finally:
        await engine.dispose()


def _build_monitor(
    *,
    now_box: list[datetime],
    channel_svc: ChannelAvailabilityService,
    store: PushQueueStore,
    limiter: TargetRateLimiter,
    dispatcher: PushDispatcher,
    groups: list[str] | None = None,
    users: list[str] | None = None,
    at_all: bool = False,
    timeout_minutes: int = 0,
    enable_screenshot: bool = False,
    last_id: int = 100,
    initialized: bool = True,
) -> DynamicMonitor:
    cfg = Config(
        dynamic_monitor_mapping={"1001": groups if groups is not None else ["20001"]},
        dynamic_monitor_user_mapping={"1001": users or []},
        dynamic_at_all={"1001": at_all},
        enable_screenshot=enable_screenshot,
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
    monitor.pinned_dynamic_ids["1001"] = None
    monitor._check_generation["1001"] = 0
    monitor.fetcher = MagicMock(spec=DynamicFetcher)
    monitor.fetcher.resolve_user_name = AsyncMock(return_value="测试UP")
    monitor.sender = DynamicSender()
    monitor._register_push_handler()
    return monitor


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_minutes", [0, 240])
async def test_outage_1350_to_1800_queues_backlog_and_auto_pushes_new(
    push_env, timeout_minutes: int
) -> None:
    """13:50-18:00 不可用，无论时限为 0 还是 240，14:00 动态和 17:50 投稿只入队，18:01 自动推送。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    now_box[0] = _utc(13, 50)
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(13, 50), still_connected=False
    )
    now_box[0] = _utc(18, 0)
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        timeout_minutes=timeout_minutes,
        enable_screenshot=True,
    )
    screenshot_mock = AsyncMock(return_value=b"fake-png-bytes")
    monitor._fetch_dynamic_screenshot = screenshot_mock

    sent_calls: list[tuple[str, str]] = []

    async def fake_send_group(gid, message, **_kwargs):
        sent_calls.append((gid, str(message)))

    d_1400 = _dyn(201, ts=_utc(14, 0), dyn_type=4, body="14点离线动态")
    d_1750 = _dyn(202, ts=_utc(17, 50), dyn_type=8, title="17点50新投稿")
    d_1801 = _dyn(203, ts=_utc(18, 1), dyn_type=4, body="18点01新动态")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(
        return_value=([d_1801, d_1750, d_1400], None)
    )

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send_group):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    # 1. 自动补发数必须为 0：只有 18:01 的新动态自动发送。
    assert len(sent_calls) == 1
    assert "203" in sent_calls[0][1]
    assert monitor.new_dynamics_total == 1
    # 2. 积压的 2 条动态延迟截图，只有 18:01 新动态触发了截图。
    assert screenshot_mock.await_count == 1
    assert screenshot_mock.await_args.args[0].id == 203
    # 3. 游标推进至最新动态，后续轮询不阻塞、不重复入队。
    assert monitor.last_dynamic_ids["1001"] == 203

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 2
    by_eid = {item.event_id: item for item in items}
    assert by_eid["201"].event_type == EVENT_TYPE_DYNAMIC
    assert by_eid["201"].enqueue_reason == REASON_OFFLINE_BACKLOG
    assert by_eid["201"].media_status == MEDIA_STATUS_DEFERRED
    assert by_eid["202"].event_type == EVENT_TYPE_VIDEO
    assert by_eid["202"].enqueue_reason == REASON_OFFLINE_BACKLOG

    # 4. 自动推送审计记录仅包含 203。
    records, rec_total = await dispatcher.list_records(trigger_mode=TRIGGER_MODE_AUTO)
    assert rec_total == 1
    assert records[0][0].event_id == "203"

    # 5. 再次手动检查/轮询不绕过队列、不重复入队。
    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send_group):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
    assert len(sent_calls) == 1
    assert await store.count_pending() == 2


@pytest.mark.asyncio
async def test_online_timeout_240m_queues_and_manual_release_not_blocked(
    push_env,
) -> None:
    """持续在线且时限 240 分钟：14:00 动态在 18:00 转入待发送，人工放行在 19:00 不再被拦截。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    now_box[0] = _utc(10, 0)
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10, 0))
    now_box[0] = _utc(18, 0)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        timeout_minutes=240,
        enable_screenshot=False,
    )

    d_1400 = _dyn(301, ts=_utc(14, 0), dyn_type=4, body="超时动态")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_1400], None))

    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    assert monitor.last_dynamic_ids["1001"] == 301

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_ONLINE_TIMEOUT

    # 19:00 人工放行（已过去 300 分钟 > 240 分钟），不得被在线推送时限拦截！
    now_box[0] = _utc(19, 0)
    manual_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        res = await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )
    assert res.accepted_ids == [items[0].id]
    manual_send.assert_awaited_once()
    assert manual_send.await_args.kwargs["at_all"] is False
    refreshed = await store.get_item(items[0].id)
    assert refreshed is not None and refreshed.status == QUEUE_STATUS_COMPLETED


@pytest.mark.asyncio
async def test_screenshot_queue_crossing_online_timeout_rechecks_before_send(
    push_env,
) -> None:
    """截图排队期间跨过在线时限：截图完成后发送前复核拦截并入队，保留已渲染快照。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    now_box[0] = _utc(10, 0)
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10, 0))
    now_box[0] = _utc(17, 59)  # 239m < 240m，截图前尚在时限内

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        timeout_minutes=240,
        enable_screenshot=True,
    )

    async def slow_screenshot(_dyn_item, **_kwargs):
        # 截图耗时 2 分钟，结束时已到 18:01 (241m >= 240m)
        now_box[0] = _utc(18, 1)
        return b"\x89PNG\r\n\x1a\nfakepng"

    monitor._fetch_dynamic_screenshot = slow_screenshot
    d_1400 = _dyn(401, ts=_utc(14, 0), body="排队跨时限")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_1400], None))

    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    assert monitor.last_dynamic_ids["1001"] == 401
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_ONLINE_TIMEOUT
    payload = json.loads(items[0].payload_json)
    assert payload["snapshot_kind"] == "rendered_message"
    assert any(
        seg.get("type") == "image"
        and str((seg.get("data") or {}).get("file", "")).startswith("push-media://")
        for seg in payload["segments"]
    )

    # 人工放行直接复用持久化截图，不再重新截图。
    second_screenshot = AsyncMock(side_effect=AssertionError("should reuse snapshot"))
    monitor._fetch_dynamic_screenshot = second_screenshot
    manual_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", manual_send):
        await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )
    manual_send.assert_awaited_once()
    sent_msg = manual_send.await_args.args[1]
    assert any(seg.type == "image" for seg in sent_msg)


@pytest.mark.asyncio
async def test_missing_pub_ts_marked_unreliable_and_queued(push_env) -> None:
    """B 站接口缺失 pub_ts 时标注不可靠，在线期间不误当作最新动态自动推送。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    now_box[0] = _utc(10, 0)
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10, 0))
    now_box[0] = _utc(18, 0)

    parsed = await DynamicFetcher(None)._parse_dynamic_item(
        {
            "id_str": "501",
            "type": "DYNAMIC_TYPE_WORD",
            "modules": {
                "module_author": {"mid": 1001, "name": "测试UP"},
                "module_dynamic": {"desc": {"text": "缺失时间字段"}},
            },
        },
        "1001",
    )
    assert parsed is not None
    assert parsed.timestamp_reliable is False

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([parsed], None))

    auto_send = AsyncMock()
    with patch.object(dm_push_handler_mod, "send_group", auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    auto_send.assert_not_awaited()
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_UNRELIABLE_EVENT_TIME
    assert items[0].event_time_reliable is False


@pytest.mark.asyncio
async def test_dual_channel_independent_recovery_no_duplicate_on_release(
    push_env,
) -> None:
    """OneBot 已在线而官方 Bot 离线：OneBot 立即推送，官方 Bot 入队；人工放行不重发 OneBot。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(17, 0))
    await channel_svc.record_channel_disconnected(
        CHANNEL_OFFICIAL_QQ, at=_utc(17, 0), still_connected=False
    )
    now_box[0] = _utc(17, 30)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["20001", "OFFICIAL_GROUP_OPENID"],
    )
    d_1730 = _dyn(601, ts=_utc(17, 30), body="双通道测试")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_1730], None))

    auto_targets: list[str] = []

    async def fake_auto_send(gid, _msg, **_kwargs):
        auto_targets.append(gid)

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_auto_send):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    assert auto_targets == ["20001"]
    assert monitor.last_dynamic_ids["1001"] == 601

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    target_map = {t.target_id: t for t in items[0].targets}
    assert target_map["20001"].status == TARGET_STATUS_SENT
    assert target_map["OFFICIAL_GROUP_OPENID"].status == TARGET_STATUS_PENDING

    # 官方通道在 18:00 恢复后人工放行，仅发 OFFICIAL_GROUP_OPENID，不重发 20001。
    now_box[0] = _utc(18, 0)
    await channel_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 0))
    manual_targets: list[str] = []

    async def fake_manual_send(gid, _msg, **_kwargs):
        manual_targets.append(gid)

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_manual_send):
        await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )
    assert manual_targets == ["OFFICIAL_GROUP_OPENID"]


@pytest.mark.asyncio
async def test_legacy_pending_delivery_migration_preserves_parts_and_media(
    push_env,
) -> None:
    """旧版 pending_deliveries 启动迁移：保留官方分段进度、转移媒体文件、推进游标且不自动补发。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    await channel_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 0))

    raw_png = b"\x89PNG\r\n\x1a\nlegacy"
    b64 = "base64://" + base64.b64encode(raw_png).decode()
    pending = PendingDelivery(
        message=Message([MessageSegment.text("旧快照文案"), MessageSegment.image(b64)]),
        groups=["OFFICIAL_GROUP_OPENID"],
        users=[],
        at_all=True,
        group_starts={"OFFICIAL_GROUP_OPENID": 2},  # part 0(@all) + part 1(text) 已确认
    )
    async with get_session() as session:
        async with session.begin():
            session.add(
                DynamicMonitorState(
                    uid="1001",
                    last_dynamic_id=500,
                    initialized=True,
                    pinned_dynamic_id=None,
                    pending_deliveries=json.dumps(
                        [{"dynamic_id": 701, "is_pinned": False, **pending.to_data()}],
                        ensure_ascii=False,
                    ),
                )
            )

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["OFFICIAL_GROUP_OPENID"],
        at_all=True,
        last_id=0,
        initialized=False,
    )
    await monitor._load_persisted_states()
    await monitor._migrate_legacy_pending_deliveries()

    # 游标已推进、旧列已清空、不自动补发
    assert monitor.last_dynamic_ids["1001"] == 701
    assert not monitor._pending_targets
    async with get_session() as session:
        row = await session.get(DynamicMonitorState, "1001")
        assert row is not None
        assert row.last_dynamic_id == 701
        assert json.loads(row.pending_deliveries) == []

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_LEGACY_PENDING
    assert items[0].event_time_reliable is False
    assert items[0].targets[0].part_progress == 2
    assert items[0].targets[0].had_at_all_prefix is True

    # 人工放行关闭 @全体 时，start 从 2 自动对齐为 1（跳过已发送的文本段，仅补发图片段）。
    captured_start: list[int] = []

    async def fake_manual_send(gid, msg, *, start=0, at_all=False, **_kwargs):
        assert at_all is False
        captured_start.append(start)

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_manual_send):
        await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )
    assert captured_start == [1]


@pytest.mark.asyncio
async def test_first_baseline_and_enqueue_db_rollback_atomicity(push_env) -> None:
    """首次订阅仅建基准不入队；队列持久化失败时回滚游标，避免静默丢消息。"""
    now_box, channel_svc, store, limiter, dispatcher, get_session = push_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(13, 50), still_connected=False
    )

    # 1. 首次订阅（initialized=False）只记录基准
    fresh_monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id=0,
        initialized=False,
    )
    d_base = _dyn(801, ts=_utc(14, 0), body="首次基准")
    fresh_monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_base], None))
    await fresh_monitor._check_user_dynamic("1001")
    assert fresh_monitor.initialized_uids["1001"] is True
    assert fresh_monitor.last_dynamic_ids["1001"] == 801
    assert await store.count_pending() == 0

    # 2. 已初始化目标遇到入队 DB 失败时，游标回滚保持 801
    d_next = _dyn(802, ts=_utc(14, 10), body="入队失败测试")
    fresh_monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_next], None))
    with patch.object(store, "enqueue", AsyncMock(side_effect=RuntimeError("db down"))):
        await fresh_monitor._check_user_dynamic("1001")
        await fresh_monitor._drain_pending_deliveries()

    assert fresh_monitor.last_dynamic_ids["1001"] == 801
    assert await store.count_pending() == 0


@pytest.mark.asyncio
async def test_brief_outage_paginated_discovery_and_active_query_unaffected(
    push_env,
) -> None:
    """短暂离线 + 跨页延迟发现不绕过队列；主动查询最新动态不受离线队列影响。"""
    now_box, channel_svc, store, limiter, dispatcher, _ = push_env
    # 17:58 短暂断线，18:00 恢复
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(17, 58), still_connected=False
    )
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    # 模拟多页翻页一次返回离线期间 17:59 延迟发现的动态和 18:02 新动态
    d_old = _dyn(901, ts=_utc(17, 59), body="短暂离线延迟发现")
    d_new = _dyn(902, ts=_utc(18, 2), body="恢复后新动态")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_new, d_old], None))

    sent_ids: list[str] = []

    async def fake_send_group(_gid, msg, **_kwargs):
        sent_ids.append(str(msg))

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send_group):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    assert len(sent_ids) == 1 and "902" in sent_ids[0]
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1 and items[0].event_id == "901"

    # 主动查询最新动态不受队列/离线影响，即使通道离线也能正常返回消息
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(18, 6), still_connected=False
    )
    query_msg = await monitor.get_latest_dynamic("1001")
    assert "902" in str(query_msg)
    assert await store.count_pending() == 1


@pytest.mark.asyncio
async def test_mixed_online_offline_enqueue_failure_preserves_offline_target_and_unreliable_ts_is_null(
    push_env,
) -> None:
    """混合在线/离线投递中入队失败不得丢弃离线目标；不可靠 pub_ts 入队时 event_time 必须为 None。"""
    now_box, channel_svc, store, limiter, dispatcher, _ = push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    await channel_svc.record_channel_disconnected(
        CHANNEL_OFFICIAL_QQ, at=_utc(17, 50), still_connected=False
    )
    now_box[0] = _utc(18, 2)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["20001", "OPENID_OFF"],
    )
    d_mix = _dyn(950, ts=_utc(18, 1), body="混合通道动态")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_mix], None))

    sent_groups: list[str] = []

    async def fake_send_group(gid, _msg, **_kwargs):
        sent_groups.append(gid)

    # 所有目标与游标共同提交。提交失败时不允许先向在线目标发送。
    with (
        patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send_group),
        patch.object(store, "enqueue", AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    assert sent_groups == []
    assert monitor.last_dynamic_ids["1001"] == 100
    assert not monitor._pending_targets
    assert await store.get_by_dedupe_key("bilibili:dynamic:1001:950") is None

    # 数据库恢复时两个目标一起落库，在线群恰好投递一次。
    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send_group):
        await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()

    assert sent_groups == ["20001"]
    assert monitor.last_dynamic_ids["1001"] == 950
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert {t.target_id: t.status for t in items[0].targets} == {
        "20001": TARGET_STATUS_SENT,
        "OPENID_OFF": TARGET_STATUS_PENDING,
    }

    # Unreliable pub_ts stores event_time=None (never fabricated fetch time).
    d_unrel = _dyn(951, ts=_utc(18, 3), body="缺时间戳动态")
    d_unrel.timestamp_reliable = False
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([d_unrel], None))
    await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()

    unrel_item = await store.get_by_dedupe_key("bilibili:dynamic:1001:951")
    assert unrel_item is not None
    assert unrel_item.event_time is None
    assert unrel_item.event_time_reliable is False

    # Stopping monitor keeps fallback DynamicPushHandler registered so historical items can still finalize.
    monitor._unregister_push_handler()
    assert dispatcher.get_handler("dynamic_monitor") is not None


@pytest.mark.asyncio
async def test_fallback_handler_marks_degraded_and_effective_at_all_total_parts(
    push_env,
) -> None:
    """回退处理器降级截图应标记 degraded；官方群续发 at_all=False 时 total_parts 不得含 @全体 段。"""

    from plugins.dynamic_monitor import push_handler as dm_handler_mod
    from plugins.dynamic_monitor.config import Config
    from plugins.dynamic_monitor.push_handler import DynamicPushHandler
    from shared.push import PlannedTarget

    _, _, store, _, _, _ = push_env
    d = _dyn(960, ts=_utc(14, 0), body="延迟截图测试")
    req = dm_handler_mod.build_dynamic_enqueue_request(
        uid="1001",
        dynamic=d,
        is_pinned=False,
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[PlannedTarget(target_type="group", target_id="OPENID_G1")],
        event_time=_utc(14, 0),
        event_time_reliable=True,
        observed_at=_utc(18, 0),
        at_all_configured=True,
        rendered_message=None,
        screenshot_enabled=True,
    )
    enq = await store.enqueue(req)
    item = await store.get_item(enq.item_id)
    assert item is not None

    handler = DynamicPushHandler(None)
    cfg = Config(
        enable_screenshot=True, dynamic_monitor_mapping={"1001": ["OPENID_G1"]}
    )
    with patch.object(Config, "from_service", return_value=cfg):
        prepared = await handler.prepare_message(item, at_all=True)
    assert prepared.media_status == "degraded"
    assert prepared.media_note is not None

    # Official QQ group mid-resume with effective at_all=False must report 1 part (not 2).
    with patch.object(dm_handler_mod, "send_group", AsyncMock()):
        res = await handler.send_to_target(
            item,
            prepared,
            item.targets[0],
            at_all=False,
            effective_start=0,
            on_part_sent=AsyncMock(),
            can_send=lambda: True,
        )
    assert res.success is True
    assert res.total_parts == 1


@pytest.mark.asyncio
async def test_round5_official_multipart_freezes_segments_and_concurrent_persist_lock(
    push_env,
) -> None:
    """Round-5 regressions:
    1) Degraded Official QQ multi-part manual release freezes segments once part 0 succeeds,
       so retry with recovered screenshot resumes from part_progress without index-out-of-range.
    2) Concurrent state_store.persist(uid) calls serialize cleanly under _persist_locks[uid].
    """
    import asyncio

    from plugins.dynamic_monitor import push_handler as dm_handler_mod
    from shared.push import CHANNEL_OFFICIAL_QQ, QUEUE_STATUS_COMPLETED, PlannedTarget

    now_box, channel_svc, store, limiter, dispatcher, _ = push_env
    await channel_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    d = _dyn(970, ts=_utc(14, 0), body="三图动态")
    d.images = [
        "https://example.com/1.jpg",
        "https://example.com/2.jpg",
        "https://example.com/3.jpg",
    ]
    req = dm_handler_mod.build_dynamic_enqueue_request(
        uid="1001",
        dynamic=d,
        is_pinned=False,
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[PlannedTarget(target_type="group", target_id="OPENID_MULTI")],
        event_time=_utc(14, 0),
        event_time_reliable=True,
        observed_at=_utc(18, 0),
        at_all_configured=False,
        rendered_message=None,
        screenshot_enabled=True,
    )
    enq = await store.enqueue(req)

    monitor = _build_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        enable_screenshot=True,
        groups=["OPENID_MULTI"],
    )
    monitor._register_push_handler()

    # Attempt 1: screenshot fails -> 4 parts [text, img1, img2, img3]; parts 0..2 succeed, part 3 fails.
    attempt = {"n": 0}
    seen_starts: list[tuple[int, int]] = []

    async def fake_send_group(
        target_id, message, *, at_all=False, start=0, on_part_sent=None, can_send=None
    ):
        from shared.adapter.outbound import convert_onebot_message

        parts = convert_onebot_message(message)
        assert 0 <= start <= len(parts), f"start={start} out of range {len(parts)}"
        seen_starts.append((start, len(parts)))
        attempt["n"] += 1
        if attempt["n"] == 1:
            assert on_part_sent is not None
            await on_part_sent(1)
            await on_part_sent(2)
            await on_part_sent(3)
            raise RuntimeError("transient part 3 error")
        assert on_part_sent is not None
        await on_part_sent(len(parts))

    with (
        patch.object(
            monitor,
            "_fetch_dynamic_screenshot",
            AsyncMock(side_effect=[None, b"\x89PNG\r\n\x1a\nfake"]),
        ),
        patch.object(dm_handler_mod, "send_group", side_effect=fake_send_group),
    ):
        await dispatcher.release_items(
            [enq.item_id], actor="admin", interval_seconds=1, wait_for_completion=True
        )
        # Attempt 2: screenshot would now succeed (2 parts), but frozen segments keep 4-part alignment!
        await dispatcher.release_items(
            [enq.item_id], actor="admin", interval_seconds=1, wait_for_completion=True
        )

    assert seen_starts[0][0] == 0
    assert seen_starts[0][1] >= 4
    assert seen_starts[1] == (3, seen_starts[0][1])
    done = await store.get_item(enq.item_id)
    assert done is not None and done.status == QUEUE_STATUS_COMPLETED

    # 2. Concurrent persist(uid) calls serialize cleanly under _persist_locks[uid].
    monitor.last_dynamic_ids["1001"] = 970
    monitor.initialized_uids["1001"] = True
    await asyncio.gather(
        monitor._persist_state("1001"),
        monitor._persist_state("1001"),
        monitor._persist_state("1001"),
    )


@pytest.mark.parametrize("change", ["timeout", "reconnect"])
async def test_late_check(push_env, change):
    from test_push_dispatcher import _VirtualClock

    now, svc, store, _, d, _db = push_env
    v = _VirtualClock()
    limiter = TargetRateLimiter(clock=v, sleep=v.sleep)
    d = PushDispatcher(store=store, channel_service=svc, rate_limiter=limiter)
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10))
    now[0] = _utc(17, 59).replace(second=55)
    m = _build_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=d,
        timeout_minutes=240 if change == "timeout" else 0,
    )
    m.fetcher.fetch_user_dynamics = AsyncMock(
        return_value=([_dyn(401, ts=_utc(14))], None)
    )
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "20001", mode="manual", interval_seconds=15
    ) as slot:
        slot.mark_sent()
    called = []

    async def fake_send(gid, msg, can_send, **kwargs):
        if can_send():
            called.append(gid)

    with patch.object(dm_push_handler_mod, "send_group", side_effect=fake_send):
        await m._check_user_dynamic("1001")
        await v.wait_for_sleepers()
        now[0] = _utc(18)
        if change == "reconnect":
            await svc.record_channel_disconnected(
                CHANNEL_ONEBOT, at=now[0], still_connected=False
            )
            await svc.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
        await v.drive_until(m._drain_pending_deliveries())
    assert (called, await store.count_pending()) == ([], 1)

    item = (await store.list_items())[0][0]
    assert item.enqueue_reason == (
        REASON_ONLINE_TIMEOUT if change == "timeout" else REASON_OFFLINE_BACKLOG
    )
    assert m.last_dynamic_ids["1001"] == 401
    assert m.new_dynamics_total == 0


async def test_auto_part_resume_preserved_when_time_limit_crossed(push_env):
    from shared.notify.delivery import DeliveryCancelledError

    now, svc, store, limiter, dispatcher, _ = push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(10))
    now[0] = _utc(17, 59)
    m = _build_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["OPENID_OFFICIAL"],
        at_all=True,
        timeout_minutes=240,
    )

    async def send_one_part(gid, msg, *, can_send, on_part_sent, **kwargs):
        assert can_send()
        await on_part_sent(1)
        now[0] = _utc(18)
        if not can_send():
            raise DeliveryCancelledError("已超时")

    with patch.object(dm_push_handler_mod, "send_group", side_effect=send_one_part):
        m.fetcher.fetch_user_dynamics = AsyncMock(
            return_value=([_dyn(402, ts=_utc(14))], None)
        )
        assert await m._check_user_dynamic("1001")
        await m._drain_pending_deliveries()
    assert await store.count_pending() == 1
    items, count = await store.list_items()
    assert count == 1
    target = items[0].targets[0]
    assert target.part_progress == 1 and target.had_at_all_prefix


async def test_video_metadata_after_restart(push_env, monkeypatch):
    """Capture the complete video before the first QQ call, even if both attempts fail."""
    from shared.push.types import ensure_utc

    now, svc, store, limiter, d, get_session = push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10))
    now[0] = _utc(15)
    monitor = _build_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=d,
        groups=["20001"],
        users=["OPENID_OFFLINE"],
    )
    video = _dyn(501, ts=_utc(14), dyn_type=8, title="review sample")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([video], None))
    snapshots = []

    async def fail(*args, **kwargs):
        async with get_session() as db:
            cursor = await db.get(DynamicMonitorState, "1001")
            item = await store.get_by_dedupe_key(
                "bilibili:dynamic:1001:501", session=db
            )
            snapshots.append(
                (
                    cursor.last_dynamic_id,
                    cursor.pending_deliveries,
                    item.event_type,
                    ensure_utc(item.event_time),
                    item.event_time_reliable,
                    {t.target_id for t in item.targets},
                )
            )
        raise RuntimeError("temporary send failure")

    monkeypatch.setattr(dm_push_handler_mod, "send_group", fail)
    monitor.sender.send_message = AsyncMock(side_effect=AssertionError("legacy send"))
    assert await monitor._check_user_dynamic("1001")
    await monitor._drain_pending_deliveries()
    monitor.sender.send_message.assert_not_awaited()
    assert (
        snapshots
        == [(501, "[]", EVENT_TYPE_VIDEO, _utc(14), True, {"20001", "OPENID_OFFLINE"})]
        * 2
    )

    now[0] = _utc(18)
    restarted_service = ChannelAvailabilityService(clock=lambda: now[0])
    await restarted_service.record_process_startup()
    await restarted_service.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
    restarted_store = PushQueueStore()
    await restarted_store.recover_interrupted_items()
    restarted = _build_monitor(
        now_box=now,
        channel_svc=restarted_service,
        store=restarted_store,
        limiter=limiter,
        dispatcher=PushDispatcher(
            store=restarted_store,
            channel_service=restarted_service,
            rate_limiter=limiter,
        ),
    )
    await restarted._load_persisted_states()
    await restarted._migrate_legacy_pending_deliveries()
    restarted.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], None))
    assert await restarted._check_user_dynamic("1001")
    await restarted._drain_pending_deliveries()
    assert restarted.last_dynamic_ids["1001"] == 501
    items, count = await restarted_store.list_items()
    assert count == 1
    row = items[0]
    assert (row.event_type, ensure_utc(row.event_time), row.event_time_reliable) == (
        EVENT_TYPE_VIDEO,
        _utc(14),
        True,
    )
    assert json.loads(row.payload_json)["dynamic"] == video.to_snapshot_dict()
    assert row.source_url == video.url
    assert {t.target_id: t.status for t in row.targets} == {
        "20001": "failed",
        "OPENID_OFFLINE": "pending",
    }
    assert len(snapshots) == 2


async def test_cursor_failure_after_staging_rolls_back_all_members(push_env):
    from sqlalchemy import select

    from shared.db.models import (
        PushBatch,
        PushPlanTarget,
        PushQueueItem,
        PushQueueTarget,
    )

    now, svc, store, limiter, d, get_session = push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10))
    m = _build_monitor(
        now_box=now, channel_svc=svc, store=store, limiter=limiter, dispatcher=d
    )
    await m._persist_state("1001")
    m.fetcher.fetch_user_dynamics = AsyncMock(
        return_value=([_dyn(301, ts=_utc(14)), _dyn(302, ts=_utc(15))], None)
    )
    persist = m._state_store.persist

    async def rollback(*args, **kwargs):
        await persist(*args, **kwargs)
        await kwargs["session"].flush()
        raise RuntimeError("rollback after staging")

    with (
        patch.object(m._state_store, "persist", side_effect=rollback),
        patch.object(d, "start_auto") as start,
    ):
        assert not await m._check_user_dynamic("1001")
        await m._drain_pending_deliveries()
        start.assert_not_called()
    assert m.last_dynamic_ids["1001"] == 100
    async with get_session() as db:
        assert (await db.get(DynamicMonitorState, "1001")).last_dynamic_id == 100
        for model in (PushBatch, PushPlanTarget, PushQueueItem, PushQueueTarget):
            assert await db.scalar(select(model)) is None


@pytest.mark.parametrize("change", ["reload", "timeout", "reconnect"])
async def test_actual_official_guard_after_first_part(push_env, monkeypatch, change):
    from types import SimpleNamespace

    from shared.adapter import outbound

    now, svc, store, limiter, dispatcher, _ = push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(10))
    now[0] = _utc(17, 59)
    m = _build_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["OPENID"],
        timeout_minutes=240,
        enable_screenshot=True,
    )
    m.fetcher.fetch_user_dynamics = AsyncMock(
        return_value=([_dyn(401, ts=_utc(14))], None)
    )
    m._fetch_dynamic_screenshot = AsyncMock(return_value=b"picture")
    sent = []

    async def send(**kwargs):
        sent.append((kwargs["group_openid"], kwargs["message"][0].type))
        if change == "reload":
            new_config = m.config.model_copy(
                update={"dynamic_monitor_mapping": {"1001": ["NEW_OPENID"]}}
            )
            with patch.object(dm_mod.Config, "from_service", return_value=new_config):
                await m.reload_config()
        if change == "timeout":
            now[0] = _utc(18)
        if change == "reconnect":
            await svc.record_channel_disconnected(
                CHANNEL_OFFICIAL_QQ, still_connected=False
            )
            await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ)

    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(
        outbound, "iter_official_bots", lambda: [SimpleNamespace(send_to_group=send)]
    )
    assert await m._check_user_dynamic("1001")
    await m._drain_pending_deliveries()
    assert sent == [("OPENID", "text")]
    row = await store.get_by_dedupe_key("bilibili:dynamic:1001:401")
    assert len(row.targets) == 1
    target = row.targets[0]
    assert target.target_id == "OPENID"
    assert target.part_progress == 1 and target.total_parts >= 2
    assert target.plan_fingerprint and target.in_flight_part is None
    if change == "reload":
        assert target.status == "unsubscribed"
    else:
        assert row.status == QUEUE_STATUS_PENDING
        with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as resume:
            await dispatcher.release_items([row.id], wait_for_completion=True)
        resume.assert_awaited_once()
        assert resume.await_args.kwargs["start"] == 1


async def test_unknown_old_offset_does_not_become_trusted_after_render(push_env):
    from shared.push import PlannedTarget

    now, svc, store, limiter, d, _ = push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ)
    _build_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=d,
        groups=["OPENID"],
    )
    request = dm_push_handler_mod.build_dynamic_enqueue_request(
        uid="1001",
        dynamic=_dyn(777, ts=_utc(14)),
        is_pinned=False,
        enqueue_reason=REASON_LEGACY_PENDING,
        event_time=None,
        event_time_reliable=False,
        observed_at=now[0],
        at_all_configured=False,
        targets=[PlannedTarget("group", "OPENID", part_progress=1)],
    )
    event = await store.enqueue(request)
    with patch.object(dm_push_handler_mod, "send_group", AsyncMock()) as send:
        for _ in range(2):
            await d.release_items([event.item_id], wait_for_completion=True)
            send.assert_not_awaited()
            saved = await store.get_item(event.item_id)
            assert saved.status == QUEUE_STATUS_PENDING
            assert saved.targets[0].part_progress == 1


async def test_legacy_video_explicit_metadata_migrates_after_rollback(push_env):
    from shared.push.types import ensure_utc

    now, svc, store, limiter, d, get_session = push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(10))
    entry = {
        **PendingDelivery(Message("快照"), ["20001"], []).to_data(),
        "dynamic_id": 888,
        "is_pinned": False,
        "event_time": _utc(14).timestamp(),
        "event_time_reliable": True,
        "event_type": EVENT_TYPE_VIDEO,
        "source_url": "https://www.bilibili.com/video/BV1test888",
    }
    async with get_session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="1001",
                initialized=True,
                last_dynamic_id=100,
                pending_deliveries=json.dumps([entry]),
            )
        )
    monitor = _build_monitor(
        now_box=now, channel_svc=svc, store=store, limiter=limiter, dispatcher=d
    )
    await monitor._load_persisted_states()
    with patch.object(store, "enqueue", side_effect=RuntimeError("db down")):
        await monitor._migrate_legacy_pending_deliveries()
        assert not await monitor._check_user_dynamic("1001")
    assert monitor.last_dynamic_ids["1001"] == 100
    assert len(monitor._pending_targets) == 1
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], None))
    with patch.object(dm_push_handler_mod, "send_group") as send:
        assert await monitor._check_user_dynamic("1001")
        await monitor._drain_pending_deliveries()
        send.assert_not_called()
    item = await store.get_by_dedupe_key("bilibili:dynamic:1001:888")
    assert item.event_type == EVENT_TYPE_VIDEO
    assert item.event_time_reliable and ensure_utc(item.event_time) == _utc(14)
    assert item.source_url == entry["source_url"]
    assert monitor.last_dynamic_ids["1001"] == 888
    assert not monitor._pending_targets
