"""Tests for PR 6 (#462): X tweet monitor unified push queue integration."""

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
    assert dispatcher.store is store
    assert dispatcher.channel_service is channel_svc
    dispatcher._rate_limiter = limiter
    monitor = XMonitor(
        cfg,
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
async def test_x_official_prefix_and_legacy_fallback_unsafe_resume(
    x_push_env,
) -> None:
    """官方 QQ 前缀与正文合并，图片转 base64，旧分段指纹不匹配时不重发。"""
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
    #    but cannot safely reuse a partial offset for a link-only fallback.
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
    assert done_legacy is not None and done_legacy.status == QUEUE_STATUS_PENDING
    assert done_legacy.targets[0].part_progress == 1
    assert done_legacy.targets[0].plan_fingerprint == "v2:old_mismatch_fp"
    assert "不能安全续发" in done_legacy.status_reason
    assert not released_msgs


@pytest.mark.asyncio
async def test_x_dual_channel_queued_target_not_marked_sent_on_retry_or_restart(
    x_push_env,
) -> None:
    """双通道一次入队，在线目标失败或重启均不得将离线目标覆写为 SENT。"""
    now_box, _, channel_svc, store, limiter, dispatcher, get_session, _ = x_push_env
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
    async with get_session() as db:
        cursor = await db.get(XMonitorState, "demo_user")
        assert cursor.last_tweet_id == "910"
        assert cursor.pending_tweet_id is None
    item = await store.get_by_dedupe_key("x:tweet:demo_user:910")
    assert {t.target_id: t.status for t in item.targets} == {
        "10001": TARGET_STATUS_FAILED,
        "OPENID_OFF": TARGET_STATUS_PENDING,
    }
    await monitor._load_persisted_states()
    await monitor._migrate_legacy_pending_deliveries()
    assert not monitor._pending_tweet_delivery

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
    assert by_tid["10001"] == TARGET_STATUS_FAILED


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
    """自动重试成功不重复入队，全 @done 旧记录迁移不得产生空 pending 项。"""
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

    send = AsyncMock(side_effect=[RuntimeError("temp err"), None])
    enqueue_spy = AsyncMock(wraps=store.enqueue)
    with (
        patch.object(xm_sender_mod, "send_group", send),
        patch.object(store, "enqueue", enqueue_spy),
    ):
        assert await monitor._process_tweet_notification("demo_user", t) == "sent"
        assert await monitor._process_tweet_notification("demo_user", t) == "queued"
    assert [call.args[0] for call in send.await_args_list] == ["10001", "10001"]
    assert enqueue_spy.await_count == 1
    assert not monitor._pending_tweet_delivery
    item = await store.get_by_dedupe_key("x:tweet:demo_user:930")
    assert {t.target_id: t.status for t in item.targets} == {
        "10001": TARGET_STATUS_SENT,
        "OPENID_OFF": TARGET_STATUS_PENDING,
    }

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
    2) Staging rolls back DB & avoids corrupting last_tweet_ids on reload TOCTOU.
    """
    from plugins.x_monitor.delivery_retry import (
        QUEUED_TARGET,
        encode_pending_tweet_ref,
    )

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

    # 2. Staging rolls back transaction & leaves re-added user's cursor untouched on generation bump.
    t_toctou = _tweet("945", created_at=_iso(17, 50), text="竞态推文")
    orig_enqueue = store.enqueue
    gen = monitor._check_generation.get("demo_user", 0)

    async def enqueue_then_reload(*args, **kwargs):
        out = await orig_enqueue(*args, **kwargs)
        monitor._bump_check_generation("demo_user")
        monitor.last_tweet_ids["demo_user"] = "0"
        return out

    with patch.object(store, "enqueue", side_effect=enqueue_then_reload):
        assert (
            await monitor._process_tweet_notification(
                "demo_user",
                t_toctou,
                check_generation=gen,
            )
            == "retry"
        )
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


async def test_offline_x_not_dropped_on_media_error(x_push_env):
    """The full 201 snapshot and the next cursor are durable while its download is blocked."""
    now, _, svc, store, limiter, dispatcher, get_session, tmp_path = x_push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(12))
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18))
    now[0] = _utc(18, 2)
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_B"],
    )
    monitor.session = MagicMock()
    old = _tweet(
        "201",
        created_at=_iso(15, 30),
        text="archive",
        media_items=[TweetMediaItem(kind="image", url="https://example.org/1.jpg")],
    )
    new = _tweet("202", created_at=_iso(18, 1), text="new")
    monitor.client = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(side_effect=[[old, new], [new]])
    monitor.client.get_tweet_by_id = AsyncMock(side_effect=RuntimeError("deleted"))
    downloading, finish = asyncio.Event(), asyncio.Event()

    async def download(*_args):
        downloading.set()
        await finish.wait()
        raise OSError("CDN unavailable")

    send = AsyncMock()
    with (
        patch.object(xm_mod, "ensure_shared_media_dir", return_value=tmp_path),
        patch.object(xm_mod, "materialize_tweet_media", side_effect=download) as fetch,
        patch.object(xm_sender_mod, "send_group", send),
    ):
        try:
            await monitor._check_user_tweets("demo_user")
            await asyncio.wait_for(downloading.wait(), 3)
            async with asyncio.timeout(3):
                while monitor.last_tweet_ids["demo_user"] != "202":
                    await asyncio.sleep(0.01)
            async with get_session() as db:
                state = await db.get(XMonitorState, "demo_user")
                assert state.last_tweet_id == "202" and not state.pending_tweet_id
                item = await store.get_by_dedupe_key(
                    "x:tweet:demo_user:201", session=db
                )
                assert {t.target_id: bool(t.owner_batch_id) for t in item.targets} == {
                    "10001": True,
                    "OPENID_B": False,
                }
                body = json.loads(item.payload_json)
                assert body["tweet"]["text"] == "archive"
                assert body["tweet"]["url"] == old.url
                assert body["media"][0]["url"] == old.media_items[0].url
        finally:
            finish.set()
            await monitor._drain_pending_deliveries()
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()
        assert monitor.client.fetch_user_tweets.await_args.kwargs["since_id"] == "202"
        fetch.assert_awaited_once()
        items, total = await store.list_items()
        assert total == 1 and items[0].event_id == "201"
        assert items[0].media_status == MEDIA_STATUS_MISSING
        assert {t.target_id: t.status for t in items[0].targets} == {
            "10001": TARGET_STATUS_SENT,
            "OPENID_B": TARGET_STATUS_PENDING,
        }
        assert [
            c.args[0] for c in send.await_args_list if "archive" in str(c.args[1])
        ] == ["10001"]
        send.reset_mock()
        await dispatcher.release_items([items[0].id], wait_for_completion=True)
        send.assert_awaited_once()
        assert send.await_args.args[0] == "OPENID_B"
        assert "archive" in str(send.await_args.args[1])
        assert old.url in str(send.await_args.args[1])
        monitor.client.get_tweet_by_id.assert_not_awaited()


async def test_auto_plan_rollback_leaves_no_cursor_or_work(x_push_env):
    from sqlalchemy import select

    from shared.db.models import PushBatch, PushPlanTarget

    now, _, svc, store, limiter, dispatcher, get_session, _ = x_push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    now[0] = _utc(18, 2)
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001", "OPENID_B"],
    )
    monitor.session = MagicMock()
    monitor.client.fetch_user_tweets = AsyncMock(
        return_value=[
            _tweet(
                "41",
                created_at=_iso(18, 1),
                media_items=[TweetMediaItem("image", "https://example.org/a.jpg")],
            ),
            _tweet("42", created_at=_iso(18, 1)),
        ]
    )
    with (
        patch.object(
            monitor._state_store, "persist", side_effect=RuntimeError("db failure")
        ),
        patch.object(xm_mod, "materialize_tweet_media") as download,
        patch.object(dispatcher, "start_auto") as start,
    ):
        await monitor._check_user_tweets("demo_user")
        await monitor._drain_pending_deliveries()
        start.assert_not_called()
        download.assert_not_called()
    async with get_session() as db:
        assert await db.scalar(select(PushBatch.id)) is None
        assert await db.scalar(select(PushPlanTarget.target_pk)) is None
        assert await db.get(XMonitorState, "demo_user") is None
    assert await store.list_items(status=None) == ([], 0)
    assert monitor.last_tweet_ids["demo_user"] == "10"


@pytest.mark.parametrize(
    "prefix,change", [(False, False), (True, False), (False, True)]
)
async def test_x_real_official_parts_resume_after_reconnect(x_push_env, prefix, change):
    from shared.adapter import outbound

    now, _, svc, store, limiter, dispatcher, _, tmp_path = x_push_env
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18))
    now[0] = _utc(18, 2)
    template = "{media}{text}" if prefix else "{text}{media}"
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["OPENID_A"],
        at_all=True,
        templates=XMessageTemplates(push=template),
    )
    img = tmp_path / "image.jpg"
    img.write_bytes(b"image")
    tweet = _tweet(
        "402",
        created_at=_iso(18, 1),
        text="body",
        media_items=[TweetMediaItem("image", "https://example.org/a.jpg", img)],
    )
    sent = []

    async def send(*, group_openid, message, msg_seq):
        sent.append((group_openid, msg_seq, str(message)))
        if len(sent) == 1 + int(prefix):
            await svc.record_channel_disconnected(
                CHANNEL_OFFICIAL_QQ, still_connected=False
            )

    bot = MagicMock()
    bot.send_to_group = AsyncMock(side_effect=send)
    with (
        patch.object(outbound, "iter_official_bots", return_value=[bot]),
        patch.object(outbound, "_OFFICIAL_MIN_INTERVAL", 0),
        patch.object(outbound, "_official_last_sent", {}),
        patch.object(outbound, "_official_locks", {}),
    ):
        await monitor._process_tweet_notification("demo_user", tweet)
        item = await store.get_by_dedupe_key("x:tweet:demo_user:402")
        target = item.targets[0]
        assert len(sent) == target.part_progress == 1 + int(prefix)
        assert target.had_at_all_prefix is prefix
        assert target.total_parts == 2 + int(prefix)
        assert target.plan_fingerprint.startswith("x3:")
        assert item.status == QUEUE_STATUS_PENDING
        if change:
            monitor.sender.templates = XMessageTemplates(push="{name}{media}")
        await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18, 3))
        await dispatcher.release_items(
            [item.id], at_all=False, wait_for_completion=True
        )
        done = await store.get_item(item.id)
        if change:
            assert len(sent) == 1
            assert done.status == QUEUE_STATUS_PENDING
            assert done.targets[0].part_progress == 1
            assert "不能安全续发" in done.status_reason
        else:
            assert len(sent) == 2 + int(prefix)
            assert sent[-1][1] == 2
            assert done.status == QUEUE_STATUS_COMPLETED
            assert done.targets[0].total_parts == done.targets[0].part_progress == 2
            assert done.targets[0].had_at_all_prefix is False


async def test_x_onebot_unknown_receipt_does_not_retry_or_move_to_another_bot(
    x_push_env,
):
    from shared.adapter import outbound
    from shared.push import TARGET_STATUS_UNCERTAIN

    now, _, svc, store, limiter, dispatcher, _, _ = x_push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    now[0] = _utc(18, 2)
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        users=["10002"],
        at_all=True,
    )
    first, second = MagicMock(), MagicMock()
    first.send_group_msg = AsyncMock(side_effect=TimeoutError())
    first.send_private_msg = AsyncMock()
    second.send_group_msg = AsyncMock()
    with (
        patch.object(xm_sender_mod, "iter_onebot_bots", return_value=[]),
        patch.object(outbound, "iter_onebot_bots", return_value=[first, second]),
    ):
        await monitor._process_tweet_notification(
            "demo_user", _tweet("405", created_at=_iso(18, 1))
        )
        item = await store.get_by_dedupe_key("x:tweet:demo_user:405")
        targets = {t.target_id: t for t in item.targets}
        assert targets["10001"].status == TARGET_STATUS_UNCERTAIN
        assert targets["10001"].total_parts == 2
        assert targets["10002"].status == TARGET_STATUS_SENT
        assert targets["10002"].part_progress == targets["10002"].total_parts == 1
        assert targets["10001"].plan_fingerprint == targets["10002"].plan_fingerprint
        release = await dispatcher.release_items([item.id], wait_for_completion=True)
        assert not release.accepted_ids
        first.send_group_msg.assert_awaited_once()
        first.send_private_msg.assert_awaited_once()
        second.send_group_msg.assert_not_awaited()


async def test_x_unverified_legacy_offset_never_infers_prefix_from_new_config(
    x_push_env,
):
    now, _, svc, store, limiter, dispatcher, _, _ = x_push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=["10001"],
        at_all=True,
    )
    monitor._pending_tweet_delivery["demo_user"] = ("406", "", [("10001", 1)], [])
    await monitor._migrate_legacy_pending_deliveries()
    monitor.client.get_tweet_by_id = AsyncMock(
        return_value=_tweet("406", created_at=_iso(17))
    )
    item = await store.get_by_dedupe_key("x:tweet:demo_user:406")
    with patch.object(xm_sender_mod, "send_group") as send:
        await dispatcher.release_items(
            [item.id], at_all=False, wait_for_completion=True
        )
        send.assert_not_awaited()
    current = await store.get_item(item.id)
    assert current.status == QUEUE_STATUS_PENDING
    assert current.targets[0].part_progress == 1
    assert not current.targets[0].had_at_all_prefix
    assert "不能安全续发" in current.status_reason


@pytest.mark.parametrize(
    "group,original_at_all", [("10001", True), ("10001", False), ("OPENID_A", True)]
)
async def test_migrated_v2_resume_uses_saved_prefix_policy(
    x_push_env, group, original_at_all
):
    now, _, svc, store, limiter, dispatcher, _, tmp_path = x_push_env
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(18))
    monitor = _make_x_monitor(
        now_box=now,
        channel_svc=svc,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=[group],
        at_all=not original_at_all,
        templates=XMessageTemplates(push="{media}{text}"),
    )
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    tweet = _tweet(
        "407",
        created_at=_iso(17),
        text="body",
        media_items=[TweetMediaItem("video", "https://example.org/v.mp4", video)],
    )
    old = monitor.sender.plan_fingerprint(
        monitor.sender.build_tweet_message(tweet), at_all_enabled=original_at_all
    )
    monitor._pending_tweet_delivery["demo_user"] = (
        "407",
        ROSTER_PREFIX + old,
        [(group, 1)],
        [],
    )
    await monitor._migrate_legacy_pending_deliveries()
    monitor.client.get_tweet_by_id = AsyncMock(return_value=tweet)
    item = await store.get_by_dedupe_key("x:tweet:demo_user:407")
    sent = []

    async def send(gid, message, **kwargs):
        assert gid == group
        sent.extend(seg.type for seg in message[kwargs.get("start", 0) :])

    with patch.object(xm_sender_mod, "send_group", side_effect=send):
        await dispatcher.release_items(
            [item.id], at_all=False, wait_for_completion=True
        )
    assert sent == (["video", "text"] if original_at_all else ["text"])
    resolved = await store.get_item(item.id)
    assert resolved.status == QUEUE_STATUS_COMPLETED
    assert resolved.targets[0].part_progress == resolved.targets[0].total_parts == 2
    assert resolved.targets[0].plan_fingerprint.startswith("x3:")
