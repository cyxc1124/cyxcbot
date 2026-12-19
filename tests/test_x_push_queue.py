"""Tests for PR 6 (#462): X tweet monitor unified push queue integration."""

from __future__ import annotations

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

from plugins.x_monitor import sender as xm_sender_mod  # noqa: E402
from plugins.x_monitor import state_store as xm_state_mod  # noqa: E402
from plugins.x_monitor import x_monitor as xm_mod  # noqa: E402
from plugins.x_monitor.config import Config  # noqa: E402
from plugins.x_monitor.delivery_retry import (  # noqa: E402
    COMPLETED_TARGET,
    ROSTER_PREFIX,
    encode_pending_targets,
    encode_pending_tweet_ref,
)
from plugins.x_monitor.sender import XSender  # noqa: E402
from plugins.x_monitor.x_monitor import XMonitor  # noqa: E402
from shared.config.message_templates import XMessageTemplates  # noqa: E402
from shared.db.models import Model, XMonitorState  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_TWEET,
    MEDIA_STATUS_MISSING,
    MEDIA_STATUS_PARTIAL_MISSING,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_PENDING,
    REASON_LEGACY_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    TRIGGER_MODE_AUTO,
    ChannelAvailabilityService,
    PlannedTarget,
    PreparedPushMessage,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    ReleaseValidationResult,
    TargetRateLimiter,
    TargetSendResult,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import dispatcher as dispatcher_mod  # noqa: E402
from shared.push import media as push_media_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402
from utils.x_api.client import XApiClient  # noqa: E402
from utils.x_api.models import TweetItem, TweetMediaItem  # noqa: E402


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, 1, hour, minute, 0, tzinfo=timezone.utc)


def _iso(hour: int, minute: int = 0) -> str:
    return _utc(hour, minute).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _tweet(
    tid: str,
    *,
    created_at: str,
    text: str = "推文正文",
    username: str = "demo_user",
    name: str = "DemoUser",
    media_items: list[TweetMediaItem] | None = None,
) -> TweetItem:
    return TweetItem(
        id=tid,
        text=text,
        created_at=created_at,
        username=username,
        name=name,
        url=f"https://x.com/{username}/status/{tid}",
        media_items=list(media_items or []),
    )


class _VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


@pytest.fixture
async def x_push_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "x_push_test.db"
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
    monkeypatch.setattr(xm_mod, "get_session", _get_session)
    monkeypatch.setattr(xm_state_mod, "get_session", _get_session)
    monkeypatch.setattr(push_media_mod, "PUSH_MEDIA_DIR", tmp_path / "push_media")

    now_box = [_utc(18, 0)]
    vclock = _VirtualClock()
    channel_svc = ChannelAvailabilityService(clock=lambda: now_box[0])
    store = PushQueueStore()
    limiter = TargetRateLimiter(clock=vclock, sleep=vclock.sleep)
    dispatcher = PushDispatcher(
        store=store, channel_service=channel_svc, rate_limiter=limiter
    )
    try:
        yield (
            now_box,
            vclock,
            channel_svc,
            store,
            limiter,
            dispatcher,
            _get_session,
            tmp_path,
        )
    finally:
        await engine.dispose()


def _make_x_monitor(
    *,
    now_box: list[datetime],
    channel_svc: ChannelAvailabilityService,
    store: PushQueueStore,
    limiter: TargetRateLimiter,
    dispatcher: PushDispatcher,
    groups: list[str] | None = None,
    users: list[str] | None = None,
    at_all: bool = False,
    last_id: str = "10",
    initialized: bool = True,
    templates: XMessageTemplates | None = None,
) -> XMonitor:
    cfg = Config(
        x_monitor_mapping={"demo_user": groups if groups is not None else ["20001"]},
        x_monitor_user_mapping={"demo_user": users or []},
        x_at_all={"demo_user": at_all},
        x_user_ids={"demo_user": "42"},
        x_display_names={"demo_user": "DemoUser"},
        message_templates=templates or XMessageTemplates(),
    )
    monitor = XMonitor(
        cfg,
        channel_service=channel_svc,
        queue_store=store,
        rate_limiter=limiter,
        dispatcher=dispatcher,
        clock=lambda: now_box[0],
    )
    monitor.is_running = True
    monitor.initialized_usernames["demo_user"] = initialized
    monitor.last_tweet_ids["demo_user"] = last_id
    monitor._user_ids["demo_user"] = "42"
    monitor._check_generation["demo_user"] = 0
    monitor.sender = XSender(templates=cfg.message_templates)
    monitor.client = XApiClient(session=MagicMock(), bearer="token")
    monitor._register_push_handler()
    return monitor


@pytest.mark.asyncio
async def test_multipage_catchup_dedupes_offline_and_pushes_new_on_same_page(
    x_push_env,
) -> None:
    """多页分轮补齐：离线积压只入队一次且自动补发为 0，与同页恢复后新帖互不阻塞。"""
    now_box, _vclock, channel_svc, store, limiter, dispatcher, _, _ = x_push_env
    await channel_svc.record_channel_disconnected(
        CHANNEL_ONEBOT, at=_utc(13, 50), still_connected=False
    )
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id="10",
    )

    # 模拟跨两轮翻页：第 1 页混有 18:01 新帖(30)与 17:50 积压帖(27)；第 2 页有 15:00(20)与 14:00(15)
    assert monitor.client is not None
    monitor.client._get_user_timeline_page = AsyncMock(
        side_effect=[
            {
                "data": [
                    {"id": "30", "text": "18点01新帖", "created_at": _iso(18, 1)},
                    {"id": "27", "text": "17点50积压", "created_at": _iso(17, 50)},
                ],
                "meta": {"next_token": "page2"},
            },
            {
                "data": [
                    {"id": "20", "text": "15点00积压", "created_at": _iso(15, 0)},
                    {"id": "15", "text": "14点00积压", "created_at": _iso(14, 0)},
                ],
                "meta": {},
            },
        ]
    )
    # 限制每轮 1 页以验证跨轮补齐
    orig_fetch = monitor.client.fetch_user_tweets

    async def capped_fetch(*args, **kwargs):
        kwargs["max_pages"] = 1
        return await orig_fetch(*args, **kwargs)

    monitor.client.fetch_user_tweets = capped_fetch

    sent_msgs: list[str] = []

    async def fake_send_group(_gid, msg, **_kwargs):
        sent_msgs.append(str(msg))

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        # 第 1 轮拉第 1 页，尚未补齐 -> 返回空，无发送无入队
        assert await monitor._check_user_tweets("demo_user") is True
        await monitor._drain_pending_deliveries()
        assert sent_msgs == []
        assert await store.count_pending() == 0

        # 第 2 轮拉完第 2 页 -> 按各自原始 created_at 分类处理
        assert await monitor._check_user_tweets("demo_user") is True
        await monitor._drain_pending_deliveries()

    # 自动推送仅包含 18:01 的新帖 30；15/20/27 仅入队
    assert len(sent_msgs) == 1
    assert "18点01新帖" in sent_msgs[0]
    assert monitor.new_tweets_total == 1
    assert monitor.last_tweet_ids["demo_user"] == "30"

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 3
    assert {item.event_id for item in items} == {"15", "20", "27"}
    assert all(item.enqueue_reason == REASON_OFFLINE_BACKLOG for item in items)

    records, rec_total = await dispatcher.list_records(trigger_mode=TRIGGER_MODE_AUTO)
    assert rec_total == 1
    assert records[0][0].event_id == "30"


@pytest.mark.asyncio
async def test_deleted_tweet_and_missing_media_preserved_and_degraded_on_release(
    x_push_env,
) -> None:
    """原帖入队后删除仍可查看保存正文与持久媒体；媒体缺失时给出明确提示并降级放行。"""
    now_box, _vclock, channel_svc, store, limiter, dispatcher, _, tmp_path = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
    )
    monitor.session = MagicMock()

    # 模拟 2 张图片：第 1 张下载成功到临时目录（随后会被 cleanup 清理），第 2 张下载失败
    temp_img = tmp_path / "temp_img_1.jpg"
    temp_img.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-data")

    async def fake_materialize(_session, tweet, _media_dir):
        tweet.media_items[0].file_path = temp_img
        tweet.media_items[1].file_path = None
        return [temp_img]

    offline_tweet = _tweet(
        "500",
        created_at=_iso(15, 30),
        text="这是一条随后会被作者删除的重要历史推文正文",
        media_items=[
            TweetMediaItem(kind="image", url="https://pbs.twimg.com/img1.jpg"),
            TweetMediaItem(kind="image", url="https://pbs.twimg.com/img2.jpg"),
        ],
    )
    monitor.client = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[offline_tweet])

    with (
        patch.object(xm_mod, "ensure_shared_media_dir", return_value=tmp_path),
        patch.object(xm_mod, "materialize_tweet_media", side_effect=fake_materialize),
        patch.object(xm_mod, "chmod_shared_media_file"),
    ):
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()

    # 临时下载文件已被 cleanup_media_files 清理，但持久媒体库保留了副本！
    assert not temp_img.exists()
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    item = items[0]
    assert item.media_status == MEDIA_STATUS_PARTIAL_MISSING
    assert "1/2" in (item.media_note or "")
    assert "随后会被作者删除" in item.summary

    # 模拟原帖已删除（client 不可用/报错），但管理员人工放行仍可发送已保存正文 + 第 1 张持久图
    monitor.client.fetch_user_tweets = AsyncMock(
        side_effect=RuntimeError("404 deleted")
    )
    sent_msgs = []

    async def fake_send_group(_gid, msg, **_kwargs):
        sent_msgs.append(msg)

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        await dispatcher.release_items(
            [item.id], actor="admin", wait_for_completion=True
        )

    assert len(sent_msgs) == 1
    assert "随后会被作者删除" in str(sent_msgs[0])
    assert any(seg.type == "image" for seg in sent_msgs[0])

    # 再测试全部媒体文件都丢失时的纯文本降级发送
    offline_tweet2 = _tweet(
        "501",
        created_at=_iso(16, 0),
        text="媒体全部丢失时的降级正文",
        media_items=[
            TweetMediaItem(kind="image", url="https://pbs.twimg.com/gone.jpg")
        ],
    )
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[offline_tweet2])

    async def fake_materialize_fail(_session, tweet, _media_dir):
        tweet.media_items[0].file_path = None
        return []

    with (
        patch.object(xm_mod, "ensure_shared_media_dir", return_value=tmp_path),
        patch.object(
            xm_mod, "materialize_tweet_media", side_effect=fake_materialize_fail
        ),
    ):
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()

    items2, total2 = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total2 == 1
    assert items2[0].media_status == MEDIA_STATUS_MISSING
    sent_msgs.clear()
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        await dispatcher.release_items(
            [items2[0].id], actor="admin", wait_for_completion=True
        )
    assert len(sent_msgs) == 1
    assert "媒体全部丢失时的降级正文" in str(sent_msgs[0])
    refreshed = await store.get_item(items2[0].id)
    assert refreshed is not None and refreshed.status == QUEUE_STATUS_COMPLETED


@pytest.mark.asyncio
async def test_partial_success_restart_subscription_and_template_change(
    x_push_env,
) -> None:
    """部分成功后重启、订阅替换及模板变化：已完成目标不重发，新增目标不收旧帖。"""
    now_box, _vclock, channel_svc, store, limiter, dispatcher, get_session, _ = (
        x_push_env
    )
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 1)

    # 1. 模拟旧版 DB 持久化中 10001 已完成(COMPLETED_TARGET)、10002 未开始(0)
    async with get_session() as session:
        async with session.begin():
            session.add(
                XMonitorState(
                    username="demo_user",
                    last_tweet_id="100",
                    initialized=True,
                    pending_tweet_id=encode_pending_tweet_ref(
                        "600", ROSTER_PREFIX + "v2:oldfp"
                    ),
                    pending_group_ids=encode_pending_targets(
                        [("10001", COMPLETED_TARGET), ("10002", 0)]
                    ),
                    pending_user_ids="",
                )
            )

    # 重启后配置变为：保留 10001、10002，并新增 10003，同时修改推送模板！
    restarted = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "10002", "10003"],
        templates=XMessageTemplates(push="[新模板] {name}: {text}\n{url}"),
    )
    await restarted._load_persisted_states()
    await restarted._migrate_legacy_pending_deliveries()

    assert restarted.last_tweet_ids["demo_user"] == "600"
    assert not restarted._pending_tweet_delivery

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_LEGACY_PENDING
    target_map = {t.target_id: t for t in items[0].targets}
    assert set(target_map.keys()) == {"10001", "10002"}
    assert target_map["10001"].status == TARGET_STATUS_SENT
    assert target_map["10002"].status == TARGET_STATUS_PENDING

    sent_groups: list[str] = []

    async def fake_send_group(gid, _msg, **_kwargs):
        sent_groups.append(gid)

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        await dispatcher.release_items(
            [items[0].id], actor="admin", wait_for_completion=True
        )

    # 10001 已完成不重发，10003 新增不收旧帖，只发 10002！
    assert sent_groups == ["10002"]


@pytest.mark.asyncio
async def test_x_and_bilibili_share_same_target_rate_limit(x_push_env) -> None:
    """同群 X 推文和 B 站动态混合放行遵守共同的 15 秒发送间隔。"""
    now_box, vclock, channel_svc, store, limiter, dispatcher, _, _ = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 1)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["20001"],
    )

    # 入队 1 条 14:00 的 X 推文
    t_1400 = _tweet("700", created_at=_iso(14, 0), text="X 14:00")
    monitor.client = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[t_1400])
    await monitor._check_user_tweets("demo_user")
    await monitor._drain_pending_deliveries()

    # 同时入队 1 条 14:05 的 B 站动态，投递到同一个群 20001
    send_timeline: list[tuple[str, float]] = []

    class _FakeBiliHandler:
        async def get_active_targets(self, _k: str):
            return {"20001"}, set()

        async def validate_before_release(self, _item):
            return ReleaseValidationResult(status="valid")

        async def prepare_message(self, _item, *, at_all: bool):
            return PreparedPushMessage(payload="bili")

        async def send_to_target(
            self,
            item,
            prepared,
            target,
            *,
            at_all,
            effective_start,
            on_part_sent,
            can_send,
        ):
            send_timeline.append((f"bili:{item.event_id}", vclock.now))
            await on_part_sent(1)
            return TargetSendResult(success=True, part_progress=1, total_parts=1)

    dispatcher.register_handler(PLUGIN_DYNAMIC_MONITOR, _FakeBiliHandler())
    bili_enq = await store.enqueue(
        PushEnqueueRequest(
            platform=PLATFORM_BILIBILI,
            source_plugin=PLUGIN_DYNAMIC_MONITOR,
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="1001",
            source_name="测试UP",
            event_id="900",
            event_time=_utc(14, 5),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "20001", CHANNEL_ONEBOT)],
        )
    )

    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 2
    x_item_id = next(i.id for i in items if i.event_type == EVENT_TYPE_TWEET)

    async def fake_x_send_group(_gid, _msg, **_kwargs):
        send_timeline.append(("x:700", vclock.now))

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_x_send_group),
    ):
        await dispatcher.release_items(
            [bili_enq.item_id, x_item_id],
            actor="admin",
            interval_seconds=15,
            wait_for_completion=True,
        )

    # 按原始事件时间从早到晚发送（X 14:00 在前，B 站 14:05 在后），且间隔恰好 15 秒！
    assert send_timeline == [("x:700", 0.0), ("bili:900", 15.0)]


@pytest.mark.asyncio
async def test_unreliable_created_at_and_db_rollback_atomicity(x_push_env) -> None:
    """缺失 created_at 保守入队；DB 写入失败时回滚游标。"""
    now_box, _vclock, channel_svc, store, limiter, dispatcher, _, _ = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        last_id="100",
    )
    bad_ts_tweet = _tweet("800", created_at="", text="缺少发布时间")
    monitor.client = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[bad_ts_tweet])

    await monitor._check_user_tweets("demo_user")
    await monitor._drain_pending_deliveries()
    items, total = await store.list_items(status=QUEUE_STATUS_PENDING)
    assert total == 1
    assert items[0].enqueue_reason == REASON_UNRELIABLE_EVENT_TIME
    assert items[0].event_time_reliable is False
    assert monitor.last_tweet_ids["demo_user"] == "800"

    # DB 异常时游标回滚保持 800
    t_fail = _tweet("801", created_at=_iso(14, 0), text="DB 故障回滚")
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[t_fail])
    with patch.object(store, "enqueue", AsyncMock(side_effect=RuntimeError("db down"))):
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()
    assert monitor.last_tweet_ids["demo_user"] == "800"
    assert await store.count_pending() == 1


@pytest.mark.asyncio
async def test_x_official_at_all_uses_dedicated_part0_and_legacy_fallback_no_deadlock(
    x_push_env,
) -> None:
    """官方 QQ @全体 走 outbound 独立 Part 0；图片放行转 base64；旧版中途续传降级不死锁。"""
    now_box, _vclock, channel_svc, store, limiter, dispatcher, get_session, tmp_path = (
        x_push_env
    )
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    await channel_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_G1"],
    )

    # 1. Official QQ X group merges @all into text Part 0 -> resuming Part 1 on manual release
    #    (at_all=False) MUST start at part 1 and NEVER re-send Part 0!
    temp_part_img = tmp_path / "part1.jpg"
    temp_part_img.write_bytes(b"\xff\xd8\xff\xe0part1-image")
    t_off = _tweet(
        "901",
        created_at=_iso(14, 0),
        text="官方分段不重复",
        media_items=[
            TweetMediaItem(
                kind="image",
                url="https://pbs.twimg.com/p1.jpg",
                file_path=temp_part_img,
            )
        ],
    )
    from plugins.x_monitor.push_handler import (
        build_x_enqueue_request,
        persist_tweet_media_to_push_store,
    )

    m_entries, m_status, m_note = persist_tweet_media_to_push_store(t_off)
    built_off = monitor.sender.build_tweet_message(t_off)
    fp_off = monitor.sender.plan_fingerprint(built_off, at_all_enabled=True)
    base_fp_off = monitor.sender.plan_fingerprint(built_off, at_all_enabled=False)
    off_enq = await store.enqueue(
        build_x_enqueue_request(
            username="demo_user",
            tweet=t_off,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_G1",
                    channel=CHANNEL_OFFICIAL_QQ,
                    status=TARGET_STATUS_FAILED,
                    part_progress=1,
                    plan_fingerprint=fp_off,
                    had_at_all_prefix=False,
                )
            ],
            event_time=_utc(14, 0),
            event_time_reliable=True,
            observed_at=_utc(18, 2),
            at_all_configured=True,
            plan_fingerprint=fp_off,
            base_plan_fingerprint=base_fp_off,
            media_entries=m_entries,
            media_status=m_status,
            media_note=m_note,
        )
    )
    official_starts: list[int] = []

    async def capture_official_send(_gid, _msg, **kwargs):
        official_starts.append(int(kwargs.get("start", -1)))

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=capture_official_send),
    ):
        await dispatcher.release_items(
            [off_enq.item_id], actor="admin", at_all=False, wait_for_completion=True
        )
    assert official_starts == [1]

    # 2. Cached push_media image is localized to base64:// on manual release for separated containers.
    monitor.session = MagicMock()
    temp_img = tmp_path / "img_b64.jpg"
    temp_img.write_bytes(b"\xff\xd8\xff\xe0hello-jpeg")

    async def fake_mat(_session, tweet, _media_dir):
        tweet.media_items[0].file_path = temp_img
        return [temp_img]

    t_img = _tweet(
        "902",
        created_at=_iso(14, 0),
        text="容器图片测试",
        media_items=[TweetMediaItem(kind="image", url="https://pbs.twimg.com/a.jpg")],
    )
    monitor.client = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(return_value=[t_img])
    with (
        patch.object(xm_mod, "ensure_shared_media_dir", return_value=tmp_path),
        patch.object(xm_mod, "materialize_tweet_media", side_effect=fake_mat),
        patch.object(xm_mod, "chmod_shared_media_file"),
    ):
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()

    img_item = await store.get_by_dedupe_key("x:tweet:demo_user:902")
    assert img_item is not None
    released_msgs = []

    async def capture_msg(_gid, m, **_kwargs):
        released_msgs.append(m)

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=capture_msg),
    ):
        await dispatcher.release_items(
            [img_item.id], actor="admin", wait_for_completion=True
        )
    img_segs = [seg for m in released_msgs for seg in m if seg.type == "image"]
    assert img_segs and all(
        str(seg.data.get("file", "")).startswith("base64://") for seg in img_segs
    )

    # 3. Legacy x_legacy_pending item with part_progress=1 + old fingerprint tries get_tweet_by_id
    #    and degrades cleanly without fingerprint mismatch deadlock when deleted.
    async with get_session() as session:
        async with session.begin():
            from sqlalchemy import delete as sa_delete

            await session.execute(sa_delete(XMonitorState))
            session.add(
                XMonitorState(
                    username="demo_user",
                    last_tweet_id="100",
                    initialized=True,
                    pending_tweet_id=encode_pending_tweet_ref(
                        "903", ROSTER_PREFIX + "v2:old_mismatch_fp"
                    ),
                    pending_group_ids=encode_pending_targets([("10001", 1)]),
                    pending_user_ids="",
                )
            )
    monitor._pending_tweet_delivery.clear()
    await monitor._load_persisted_states()
    await monitor._migrate_legacy_pending_deliveries()
    legacy_item = await store.get_by_dedupe_key("x:tweet:demo_user:903")
    assert legacy_item is not None

    monitor.client.get_tweet_by_id = AsyncMock(return_value=None)
    released_msgs.clear()
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=capture_msg),
    ):
        await dispatcher.release_items(
            [legacy_item.id], actor="admin", wait_for_completion=True
        )
    monitor.client.get_tweet_by_id.assert_awaited_once_with("903")
    done_legacy = await store.get_item(legacy_item.id)
    assert done_legacy is not None and done_legacy.status == QUEUE_STATUS_COMPLETED
    assert len(released_msgs) == 1 and "903" in str(released_msgs[0])


@pytest.mark.asyncio
async def test_x_dual_channel_queued_target_not_marked_sent_on_retry_or_restart(
    x_push_env,
) -> None:
    """双通道部分入队目标标记为 QUEUED_TARGET，后续在线目标再回退入队或重启迁移时不得覆写为 SENT。"""
    from plugins.x_monitor.delivery_retry import QUEUED_TARGET
    from shared.push import TARGET_STATUS_PENDING

    now_box, _, channel_svc, store, limiter, dispatcher, _, _ = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    # Official QQ offline
    now_box[0] = _utc(18, 2)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_OFF"],
        last_id="100",
    )
    t_mix = _tweet("910", created_at=_iso(18, 1), text="双通道混合推文")

    # Round 1: OneBot fails transiently online, Official QQ enqueues into PushQueueItem.
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(
            xm_sender_mod, "send_group", AsyncMock(side_effect=RuntimeError("temp err"))
        ),
    ):
        res1 = await monitor._process_tweet_notification(
            "demo_user", t_mix, check_generation=None
        )
    assert res1 == "retry"
    pending_entry = monitor._pending_tweet_delivery.get("demo_user")
    assert pending_entry is not None
    assert ("OPENID_OFF", QUEUED_TARGET) in pending_entry[2]

    # Round 2: OneBot also goes offline -> falls back to queue -> OPENID_OFF MUST stay PENDING!
    await channel_svc.record_channel_disconnected(CHANNEL_ONEBOT)
    res2 = await monitor._process_tweet_notification(
        "demo_user", t_mix, check_generation=None
    )
    assert res2 == "queued"

    item = await store.get_by_dedupe_key("x:tweet:demo_user:910")
    assert item is not None
    by_tid = {tg.target_id: tg.status for tg in item.targets}
    assert by_tid["OPENID_OFF"] == TARGET_STATUS_PENDING
    assert by_tid["10001"] in (TARGET_STATUS_PENDING, "failed")


@pytest.mark.asyncio
async def test_x_legacy_refetch_video_persists_durably_and_accepts_at_all_fp(
    x_push_env,
) -> None:
    """旧版待重试记录回源补抓视频时不得因缺模块报错或提前删文件，且 at_all=False 放行不误拒旧 at_all 指纹。"""
    from plugins.x_monitor.push_handler import XPushHandler
    from utils.x_api import download as x_download_mod

    now_box, _, channel_svc, store, limiter, dispatcher, _, tmp_path = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        last_id="100",
    )
    monitor.session = MagicMock()

    refetched = _tweet(
        "920",
        created_at=_iso(14, 0),
        text="带视频的历史推文",
        media_items=[TweetMediaItem(kind="video", url="https://video.twimg.com/v.mp4")],
    )
    temp_video = tmp_path / "temp_video.mp4"
    temp_video.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    async def fake_materialize(_session, tweet, _media_dir):
        tweet.media_items[0].file_path = temp_video
        return [temp_video]

    # Compute the legacy at_all=True fingerprint that old XMonitorState would have stored.
    refetched.media_items[0].file_path = temp_video
    legacy_msg = monitor.sender.build_tweet_message(refetched)
    legacy_at_all_fp = monitor.sender.plan_fingerprint(legacy_msg, at_all_enabled=True)
    refetched.media_items[0].file_path = None

    from shared.push import build_request_from_legacy_x_pending

    req = build_request_from_legacy_x_pending(
        "demo_user",
        tweet_id="920",
        fingerprint=legacy_at_all_fp,
        group_entries=[("10001", 2)],
        user_entries=[],
        at_all_configured=True,
    )
    enq = await store.enqueue(req)
    item = await store.get_item(enq.item_id)
    assert item is not None

    monitor.client.get_tweet_by_id = AsyncMock(return_value=refetched)
    handler = XPushHandler(monitor)
    with patch.object(
        x_download_mod, "materialize_tweet_media", side_effect=fake_materialize
    ):
        prepared = await handler.prepare_message(item, at_all=False)

    # Temp file was cleaned, but message video points to durable push_media file still on disk!
    assert not temp_video.exists()
    vid_segs = [seg for seg in prepared.payload["message"] if seg.type == "video"]
    assert len(vid_segs) == 1
    vid_path = Path(str(vid_segs[0].data["file"]).removeprefix("file://"))
    assert vid_path.is_file()

    # Releasing with at_all=False and effective_start=1 accepts legacy_at_all_fp!
    sent_calls = []

    async def fake_send_group(gid, msg, **_kwargs):
        sent_calls.append((gid, msg))

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=fake_send_group),
    ):
        res = await handler.send_to_target(
            item,
            prepared,
            item.targets[0],
            at_all=False,
            effective_start=1,
            on_part_sent=AsyncMock(),
            can_send=lambda: True,
        )
    assert res.success is True
    assert len(sent_calls) >= 1 and any(
        seg.type == "video" for _, msg in sent_calls for seg in msg
    )


@pytest.mark.asyncio
async def test_x_known_groups_respects_queued_target_and_legacy_all_done_no_phantom(
    x_push_env,
) -> None:
    """full_roster 重试成功时不得把已入队目标重新加入 failed_groups；全 @done 旧记录迁移不得产生空 pending 项。"""
    from plugins.x_monitor.delivery_retry import QUEUED_TARGET
    from shared.push import TARGET_STATUS_PENDING

    now_box, _, channel_svc, store, limiter, dispatcher, get_session, _ = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 2)

    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_OFF"],
        last_id="100",
    )
    t = _tweet("930", created_at=_iso(18, 1), text="双通道成功重试推文")

    # Attempt 1: 10001 fails transiently, OPENID_OFF enqueues -> OPENID_OFF recorded as QUEUED_TARGET.
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(
            xm_sender_mod, "send_group", AsyncMock(side_effect=RuntimeError("temp err"))
        ),
    ):
        assert (
            await monitor._process_tweet_notification(
                "demo_user", t, check_generation=None
            )
            == "retry"
        )
    assert ("OPENID_OFF", QUEUED_TARGET) in monitor._pending_tweet_delivery[
        "demo_user"
    ][2]

    # Attempt 2: 10001 succeeds -> completes cleanly without re-enqueuing OPENID_OFF as failed!
    enqueue_spy = AsyncMock(wraps=store.enqueue)
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", AsyncMock()),
        patch.object(store, "enqueue", enqueue_spy),
    ):
        assert (
            await monitor._process_tweet_notification(
                "demo_user", t, check_generation=None
            )
            == "sent"
        )
    assert enqueue_spy.await_count == 0
    item = await store.get_by_dedupe_key("x:tweet:demo_user:930")
    assert item is not None
    assert (
        next(tg for tg in item.targets if tg.target_id == "OPENID_OFF").status
        == TARGET_STATUS_PENDING
    )

    # All-COMPLETED legacy pending row must advance cursor without creating a phantom pending item.
    async with get_session() as session:
        async with session.begin():
            from sqlalchemy import delete as sa_delete

            await session.execute(sa_delete(XMonitorState))
            session.add(
                XMonitorState(
                    username="demo_user",
                    last_tweet_id="930",
                    initialized=True,
                    pending_tweet_id=encode_pending_tweet_ref("931", "v2:fp"),
                    pending_group_ids=encode_pending_targets(
                        [("10001", COMPLETED_TARGET)]
                    ),
                    pending_user_ids="",
                )
            )
    monitor._pending_tweet_delivery.clear()
    await monitor._load_persisted_states()
    await monitor._migrate_legacy_pending_deliveries()
    assert monitor.last_tweet_ids["demo_user"] == "931"
    assert await store.get_by_dedupe_key("x:tweet:demo_user:931") is None


@pytest.mark.asyncio
async def test_round5_x_empty_after_filter_and_enqueue_toctou_rollback(
    x_push_env,
) -> None:
    """Round-5 regressions:
    1) After filtering completed/queued targets, 0 remaining targets immediately advances cursor
       without downloading media or creating a phantom PushQueueItem.
    2) _enqueue_and_advance rolls back DB & avoids corrupting last_tweet_ids on reload TOCTOU.
    """
    from plugins.x_monitor.delivery_retry import (
        QUEUED_TARGET,
        encode_pending_tweet_ref,
    )
    from plugins.x_monitor.push_handler import build_x_enqueue_request
    from shared.push import REASON_OFFLINE_BACKLOG, PlannedTarget

    now_box, _, channel_svc, store, limiter, dispatcher, _, _ = x_push_env
    await channel_svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 0))
    now_box[0] = _utc(18, 5)

    # 1. Target 10002 removed from mapping while 10001 was already QUEUED_TARGET -> immediate return, 0 downloads.
    monitor = _make_x_monitor(
        now_box=now_box,
        channel_svc=channel_svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        last_id="935",
    )
    t_media = _tweet(
        "940",
        created_at=_iso(18, 4),
        text="带图推文",
        media_items=[
            TweetMediaItem(kind="image", url="https://pbs.twimg.com/media/abc.jpg")
        ],
    )
    monitor._pending_tweet_delivery["demo_user"] = (
        "940",
        encode_pending_tweet_ref("940", "v2:fp"),
        [("10001", QUEUED_TARGET), ("10002", 0)],
        [],
    )
    monitor.session = MagicMock()
    dl_spy = AsyncMock(side_effect=AssertionError("must not download media"))
    with patch.object(xm_mod, "materialize_tweet_media", dl_spy):
        res = await monitor._process_tweet_notification(
            "demo_user", t_media, check_generation=None
        )
    assert res == "queued"
    assert monitor.last_tweet_ids["demo_user"] == "940"
    assert "demo_user" not in monitor._pending_tweet_delivery
    assert await store.get_by_dedupe_key("x:tweet:demo_user:940") is None

    # 2. _enqueue_and_advance rolls back transaction & leaves re-added user's cursor untouched on generation bump.
    t_toctou = _tweet("945", created_at=_iso(17, 50), text="竞态推文")
    req = build_x_enqueue_request(
        username="demo_user",
        tweet=t_toctou,
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[PlannedTarget(target_type="group", target_id="10001")],
        event_time=_utc(17, 50),
        event_time_reliable=True,
        observed_at=_utc(18, 5),
        at_all_configured=False,
    )
    orig_enqueue = store.enqueue
    gen = monitor._check_generation.get("demo_user", 0)

    async def enqueue_then_reload(*args, **kwargs):
        out = await orig_enqueue(*args, **kwargs)
        monitor._bump_check_generation("demo_user")
        monitor.last_tweet_ids["demo_user"] = "0"
        return out

    with patch.object(store, "enqueue", side_effect=enqueue_then_reload):
        ok = await monitor._enqueue_and_advance(
            username="demo_user",
            tweet=t_toctou,
            request=req,
            check_generation=gen,
            advance_cursor=True,
        )
    assert ok is False
    assert monitor.last_tweet_ids["demo_user"] == "0"
    assert await store.get_by_dedupe_key("x:tweet:demo_user:945") is None


async def test_new_group_inherits_history(x_push_env):
    now, v, svc, store, limiter, dispatcher, _, _ = x_push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18))
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    now[0] = _utc(18, 2)
    m = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        last_id="100",
    )
    t = _tweet("910", created_at=_iso(18, 1), text="before subscription")
    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(
            xm_sender_mod, "send_group", AsyncMock(side_effect=RuntimeError("temp err"))
        ),
    ):
        assert (
            await m._process_tweet_notification("demo_user", t, check_generation=None)
            == "retry"
        )
    await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    m.config.x_monitor_mapping["demo_user"] = ["10001", "10002"]
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18, 4))
    now[0] = _utc(18, 5)
    assert (
        await m._process_tweet_notification("demo_user", t, check_generation=None)
        == "queued"
    )
    item = await store.get_by_dedupe_key("x:tweet:demo_user:910")
    sent = []

    async def send(gid, msg, **kwargs):
        sent.append(gid)

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=send),
    ):
        await dispatcher.release_items([item.id], wait_for_completion=True)
    assert sent == ["10001"]


async def test_x_reconnect_while_waiting(x_push_env):
    import asyncio

    from test_push_dispatcher import TargetRateLimiter, _VirtualClock

    now, _, svc, store, _, dispatcher, _, _ = x_push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18))
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    now[0] = _utc(18, 2)
    v = _VirtualClock()
    limiter = TargetRateLimiter(clock=v, sleep=v.sleep)
    m = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        last_id="100",
    )
    t = _tweet("910", created_at=_iso(18, 1), text="before reconnection")
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "10001", mode="manual", interval_seconds=15
    ) as slot:
        slot.mark_sent()
    sent = []

    async def send(gid, msg, can_send, **kwargs):
        if can_send():
            sent.append(gid)

    with (
        patch.object(xm_sender_mod, "messaging_bots", return_value=[MagicMock()]),
        patch.object(xm_sender_mod, "send_group", side_effect=send),
    ):
        task = asyncio.create_task(
            m._process_tweet_notification("demo_user", t, check_generation=None)
        )
        await v.wait_for_sleepers()
        await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
        now[0] = _utc(18, 2).replace(second=5)
        await svc.record_channel_connected(CHANNEL_ONEBOT, at=now[0])
        now[0] = _utc(18, 2).replace(second=15)
        await v.drive_until(task)
    assert (sent, await store.count_pending()) == ([], 1)
