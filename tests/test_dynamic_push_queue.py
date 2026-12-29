"""Bilibili polling through the platform, HTTP admin and the real outbound adapter."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _selection
from test_push_legacy_time import plugin as plugin
from test_push_policy import INTERVAL, TIMEOUT, _patch
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.db.models import (
    DynamicMonitorState,
    DynamicTimelineCapture,
    PushAttempt,
    PushSubscriptionState,
)
from shared.push import CHANNEL_ONEBOT, media
from shared.push.permit import SubmissionPermit
from utils.bilibili_api import DynamicFetcher, DynamicItem


def post(number=201, *, age=0, video=False, reliable=True):
    item = DynamicItem(
        number,
        100,
        "测试作者",
        (utcnow() - timedelta(seconds=age)).timestamp(),
        8 if video else 4,
        title=f"作品 {number}",
        body_text=f"内容 {number}",
        timestamp_from_api=reliable,
    )
    if video:
        item.url = f"https://www.bilibili.com/video/BV{number}"
    return item


@pytest.fixture
async def feed(api_env, plugin, tmp_path, monkeypatch):
    module = plugin("dynamic_monitor", "dynamic_monitor")
    d = api_env["dispatcher"]
    monkeypatch.setattr(plugin("dynamic_monitor"), "get_session", d.session)
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "media")
    await _patch(api_env, {INTERVAL: 1})
    posts = []

    async def group(*, group_id, message, **kw):
        posts.append(("group", str(group_id), str(message)))
        return {"message_id": len(posts)}

    async def user(*, user_id, message, **kw):
        posts.append(("user", str(user_id), str(message)))
        return {"message_id": len(posts)}

    bot = SimpleNamespace(send_group_msg=group, send_private_msg=user)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    monitors = []

    async def start(
        *, groups=("10001",), users=(), baseline=True, pin=None, screenshots=False
    ):
        config = module.Config(
            dynamic_monitor_mapping={"100": list(groups)},
            dynamic_monitor_user_mapping={"100": list(users)},
            enable_screenshot=screenshots,
        )
        monitor = module.DynamicMonitor(config, dispatcher=d)
        monitor.fetcher = DynamicFetcher(object())
        monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([], pin))
        monitor.sender = module.DynamicSender(config.message_templates)
        await monitor._load_persisted_states()
        await monitor._connect_queue()
        monitor.is_running = True
        monitors.append(monitor)
        if baseline and not monitor.initialized_uids["100"]:
            assert await monitor._check_user_dynamic("100")
        return monitor

    yield SimpleNamespace(
        start=start,
        posts=posts,
        bot=bot,
        d=d,
        env=api_env,
        channels=api_env["ch_svc"],
        module=module,
    )
    for m in monitors:
        await m._drain_pending_deliveries()


async def poll(m, items, pin=None):
    m.fetcher.fetch_user_dynamics.return_value = items, pin
    result = await m.run_manual_check(["100"])
    assert result == {"checked": ["100"], "failed": []}
    await m._drain_pending_deliveries()


async def release(feed, *items, **options):
    result = await _api(
        feed.env,
        "queue/release",
        {"items": [_selection(item) for item in items], **options},
    )
    if result["batch"]:
        await feed.d.wait_for_batch(result["batch"]["id"])
    return result


@pytest.mark.parametrize("timeout", [0, 240])
async def test_restart_holds_old_post_and_recent_video_but_not_online_news(
    feed, timeout
):
    await _patch(feed.env, {TIMEOUT: timeout})
    m = await feed.start(screenshots=True)
    m._fetch_dynamic_screenshot = AsyncMock(return_value=b"post")
    await poll(m, [post(203), post(202, video=True, age=600), post(201, age=14400)])
    assert m.last_dynamic_ids["100"] == 203
    assert len(feed.posts) == m._fetch_dynamic_screenshot.await_count == 1
    assert "203" in feed.posts[0][2]
    assert (await _api(feed.env, "summary"))["pending_count"] == 2
    queue = await _api(feed.env, "queue?category=bilibili_dynamic")
    rows = {row["event_type"]: row for row in queue["items"]}
    assert queue["total"] == queue["pending_total"] == 2
    assert rows["video"]["source_url"].endswith("/BV202")
    assert all(
        row["handler_available"] and row["enqueue_reason"] == "offline_backlog"
        for row in rows.values()
    )
    m2 = await feed.start(screenshots=True)
    m2._fetch_dynamic_screenshot = m._fetch_dynamic_screenshot
    await poll(m2, [post(203), post(202), post(201)])
    assert len(feed.posts) == 1
    await release(
        feed, rows["dynamic"], command_id="first", expected_interval_seconds=1
    )
    await release(
        feed, rows["dynamic"], command_id="first", expected_interval_seconds=1
    )
    assert len(feed.posts) == 2 and "201" in feed.posts[-1][2]
    await _api(feed.env, "queue/ignore", {"items": [_selection(rows["video"])]})
    assert (await _api(feed.env, "summary"))["pending_count"] == 0
    assert (await _api(feed.env, "records?trigger_mode=manual"))["total"] == 2


@pytest.mark.parametrize("reliable,age", [(False, 0), (True, -3600)])
async def test_untrusted_time_becomes_pending(feed, reliable, age):
    m = await feed.start()
    await poll(m, [post(age=age, reliable=reliable)])
    (item,) = (await _api(feed.env, "queue"))["items"]
    assert item["event_time"] is None and not item["event_time_reliable"]
    assert not feed.posts
    await release(feed, item)
    assert len(feed.posts) == 1 and "发布时间未知" in feed.posts[0][2]


async def test_online_cutoff_before_render_and_manual_release(feed):
    c = feed.channels
    await c.record_channel_disconnected(
        CHANNEL_ONEBOT, still_connected=False, at=utcnow() - timedelta(hours=6)
    )
    await c.record_channel_connected(CHANNEL_ONEBOT, at=utcnow() - timedelta(hours=5))
    await _patch(feed.env, {TIMEOUT: 240})
    m = await feed.start(screenshots=True)
    m._fetch_dynamic_screenshot = AsyncMock(return_value=b"pic")
    await poll(m, [post(age=14400)])
    (item,) = (await _api(feed.env, "queue"))["items"]
    assert item["enqueue_reason"] == "online_timeout"
    assert not feed.posts and not m._fetch_dynamic_screenshot.await_count
    await release(feed, item)
    assert len(feed.posts) == m._fetch_dynamic_screenshot.await_count == 1


async def test_rollback_keeps_page_but_does_not_publish_or_advance(feed, monkeypatch):
    m = await feed.start()
    m.fetcher.fetch_user_dynamics.return_value = [post()], None
    original = feed.d.stage_event

    async def fail(*a, **kw):
        await original(*a, **kw)
        raise RuntimeError("rollback before cursor")

    with monkeypatch.context() as patch:
        patch.setattr(feed.d, "stage_event", fail)
        assert not await m._check_user_dynamic("100")
    async with feed.d.session() as db:
        assert (await db.get(DynamicMonitorState, "100")).last_dynamic_id == 0
        assert await db.get(DynamicTimelineCapture, ("100", "201"))
    assert not feed.posts and m.last_dynamic_ids["100"] == 0
    assert (await _api(feed.env, "queue?status=all"))["total"] == 0
    await poll(m, [])
    assert len(feed.posts) == 1 and m.last_dynamic_ids["100"] == 201


async def test_first_subscription_then_paginated_retry_preserves_scope(feed):
    m = await feed.start(baseline=False)
    await poll(m, [post(100)])
    assert not feed.posts and m.last_dynamic_ids["100"] == 100
    m.fetcher = DynamicFetcher(object())

    def make(number):
        return {
            "id_str": str(number),
            "modules": {
                "module_author": {
                    "mid": 100,
                    "name": "测试作者",
                    "pub_ts": int(utcnow().timestamp()),
                }
            },
        }

    pages = AsyncMock(
        side_effect=[
            {"items": [make(203)], "has_more": True, "offset": "2"},
            None,
            {"items": [make(203)], "has_more": True, "offset": "2"},
            {"items": [make(202)], "offset": "3"},
            {"items": [make(201), make(100)]},
        ]
    )
    m.fetcher._fetch_user_dynamic_page = pages
    assert not await m._check_user_dynamic("100")
    assert m.last_dynamic_ids["100"] == 100 and not feed.posts
    assert not await m._check_user_dynamic("100")
    assert m.last_dynamic_ids["100"] == 100 and not feed.posts
    m.config.dynamic_monitor_mapping["100"].append("10002")
    await feed.channels.record_channel_disconnected("onebot", still_connected=False)
    await feed.channels.record_channel_connected("onebot")
    assert await m._check_user_dynamic("100")
    await m._drain_pending_deliveries()
    assert m.last_dynamic_ids["100"] == 203 and not feed.posts
    pending = (await _api(feed.env, "queue"))["items"]
    assert sorted(r["event_id"] for r in pending) == ["201", "202", "203"]
    recent = next(r for r in pending if r["event_id"] == "203")
    assert [t["target_id"] for t in recent["targets"]] == ["10001"]
    async with feed.d.session() as db:
        assert not list(await db.scalars(select(DynamicTimelineCapture)))


async def test_legacy_snapshot_consumed_once_without_replay(feed):
    data = dict(
        dynamic_id=201,
        is_pinned=False,
        event_type="video",
        message=[{"type": "text", "data": {"text": "历史正文"}}],
        groups=["10001"],
        users=[],
        at_all=False,
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100",
                initialized=True,
                last_dynamic_id=100,
                pending_deliveries=json.dumps([data]),
            )
        )
    m = await feed.start()
    assert not m._pending_targets and m.last_dynamic_ids["100"] == 201
    await feed.start()
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert not feed.posts and row["event_type"] == "video" and row["event_time"] is None
    await release(feed, row)
    assert feed.posts == [("group", "10001", "历史正文")]


async def test_late_disconnect_between_pages_and_new_targets_cannot_gain_approval(feed):
    m = await feed.start(users=["20001"])

    async def page(*a, **kw):
        await feed.channels.record_channel_disconnected("onebot", still_connected=False)
        await feed.channels.record_channel_connected("onebot")
        m.config.dynamic_monitor_mapping["100"].append("10002")
        return [post()], None

    m.fetcher.fetch_user_dynamics = page
    assert await m._check_user_dynamic("100")
    await m._drain_pending_deliveries()
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert not feed.posts and row["target_counts"]["pending"] == 2
    await release(feed, row)
    assert {(k, v) for k, v, _ in feed.posts} == {("group", "10001"), ("user", "20001")}


async def test_pending_members_are_never_replaced_during_page_fetch(feed):
    from shared.push.subscriptions import update_subscriptions

    m = await feed.start(groups=["10001", "10002"])

    async def feed_changed(*args, **kwargs):
        for names in (["10002"], ["10001", "10002", "10003"]):
            async with feed.d.session() as db, db.begin():
                await update_subscriptions(
                    db,
                    "dynamic_monitor",
                    "100",
                    {("group", n) for n in names},
                    previous={("group", "10001"), ("group", "10002")},
                )
        return [post()], None

    m.fetcher.fetch_user_dynamics = feed_changed
    assert await m._check_user_dynamic("100")
    await m._drain_pending_deliveries()
    assert [sent[1] for sent in feed.posts] == ["10002"]


async def test_lost_post_commit_handoff_does_not_create_a_second_plan(
    feed, monkeypatch
):
    m = await feed.start()
    with monkeypatch.context() as patch:
        patch.setattr(feed.d, "start_auto", lambda event: None)
        await poll(m, [post()])
    assert not feed.posts
    await feed.d.store.recover_interrupted_items()
    await poll(m, [post()])
    assert not feed.posts
    (row,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, row)
    assert len(feed.posts) == 1


async def test_cancel_poll_during_fetch_does_not_advance_or_send(feed, monkeypatch):
    m = await feed.start()
    block = asyncio.Event()

    async def hold(*args, **kwargs):
        block.set()
        await asyncio.Future()

    m.fetcher.fetch_user_dynamics = hold
    monkeypatch.setattr(feed.module, "remove_poll_job", lambda: None)
    task = asyncio.create_task(m._check_user_dynamic("100"))
    await asyncio.wait_for(block.wait(), 3)
    await asyncio.wait_for(m.stop_monitoring(), 3)
    assert not await task
    assert m.last_dynamic_ids["100"] == 0 and not feed.posts
    assert feed.d.get_handler("dynamic_monitor") is None


async def test_source_order_survives_slow_render(feed):
    m = await feed.start(screenshots=True)
    started, done = asyncio.Event(), asyncio.Event()

    async def render(item):
        if item.id == 201:
            started.set()
            await done.wait()
        return b"card"

    m._fetch_dynamic_screenshot = render
    m.fetcher.fetch_user_dynamics.return_value = [post(201)], None
    try:
        assert await m._check_user_dynamic("100")
        await asyncio.wait_for(started.wait(), 3)
        m.fetcher.fetch_user_dynamics.return_value = [post(202)], None
        assert await asyncio.wait_for(m._check_user_dynamic("100"), 3)
        assert m.last_dynamic_ids["100"] == 202 and not feed.posts
    finally:
        done.set()
        await m._drain_pending_deliveries()
    assert (
        len(feed.posts) == 2 and "201" in feed.posts[0][2] and "202" in feed.posts[1][2]
    )


async def test_queued_screenshot_observes_shorter_live_deadline(feed, monkeypatch):
    m = await feed.start(screenshots=True)
    c = feed.channels
    await c.record_channel_disconnected(
        "onebot", still_connected=False, at=utcnow() - timedelta(minutes=10)
    )
    await c.record_channel_connected("onebot", at=utcnow() - timedelta(minutes=9))
    m._screenshot_semaphore = asyncio.Semaphore(0)
    queued = asyncio.Event()
    capture = AsyncMock(return_value=(b"card", None, None))
    monkeypatch.setattr(feed.module, "get_dynamic_screenshot", capture)
    original = m._fetch_dynamic_screenshot

    async def observe(*a, **kw):
        queued.set()
        return await original(*a, **kw)

    m._fetch_dynamic_screenshot = observe
    m.fetcher.fetch_user_dynamics.return_value = [post(age=120)], None
    try:
        assert await m._check_user_dynamic("100")
        await asyncio.wait_for(queued.wait(), 3)
        await _patch(feed.env, {TIMEOUT: 1})
    finally:
        m._screenshot_semaphore.release()
        await asyncio.wait_for(m._drain_pending_deliveries(), 5)
    assert not feed.posts and not capture.await_count
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["enqueue_reason"] == "online_timeout"


@pytest.mark.parametrize("kind", ["group", "user"])
async def test_qq_recovers_after_onebot_success_without_repeat(feed, qq, kind):
    _, _, _, official, _ = qq
    c = feed.channels
    await c.record_channel_disconnected("official_qq", still_connected=False)
    m = await feed.start(
        groups=["10001", "OPENID_B"] if kind == "group" else ["10001"],
        users=["OPENID_B"] if kind == "user" else [],
    )
    await poll(m, [post()])
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["target_counts"]["sent"] == row["target_counts"]["pending"] == 1
    assert len(feed.posts) == 1 and not official
    await c.record_channel_connected("official_qq")
    await poll(m, [post()])
    assert not official
    await release(feed, row)
    detail = await _api(feed.env, f"queue/{row['id']}")
    assert detail["status"] == "completed" and detail["target_counts"]["sent"] == 2
    assert len(feed.posts) == len(official) == 1
    assert "OPENID_B" in official[0][1]


async def test_legacy_qq_resumes_only_the_unconfirmed_body(feed, qq):
    from nonebot.adapters.onebot.v11 import Message

    from shared.notify.delivery import PendingDelivery

    _, _, _, official, _ = qq
    message = Message("原始正文")
    old = PendingDelivery(message, ["OPENID_B"], [], True)
    data = dict(
        old.to_data(), dynamic_id=202, is_pinned=False, group_starts={"OPENID_B": 1}
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100",
                initialized=True,
                last_dynamic_id=199,
                pending_deliveries=json.dumps([data]),
            )
        )
    await feed.start(groups=["OPENID_B"])
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["targets"][0]["part_progress"] == 1
    assert not official
    await release(feed, row)
    assert len(official) == 1 and official[0][1].endswith("/messages")
    assert [
        a["part_key"]
        for a in (await _api(feed.env, f"queue/{row['id']}"))["delivery_attempts"]
        if a["status"] == "confirmed"
    ][-1] == "body:0"


async def test_pending_after_failed_legacy_import_cannot_bypass_queue(
    feed, monkeypatch
):
    data = dict(
        dynamic_id=201,
        is_pinned=False,
        groups=["10001"],
        users=[],
        at_all=False,
        message=[{"type": "text", "data": {"text": "历史"}}],
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100",
                initialized=True,
                last_dynamic_id=100,
                pending_deliveries=json.dumps([data]),
            )
        )
    with monkeypatch.context() as patch:
        patch.setattr(feed.d.store, "enqueue", AsyncMock(side_effect=OSError("busy")))
        m = await feed.start()
        assert not await m._check_user_dynamic("100")
        m.fetcher.fetch_user_dynamics.assert_not_awaited()
        async with feed.d.session() as db:
            assert json.loads(
                (await db.get(DynamicMonitorState, "100")).pending_deliveries
            ) == [data]
    await poll(m, [post()])
    assert not feed.posts and (await _api(feed.env, "summary"))["pending_count"] == 1


async def test_committed_baseline_recovers_in_same_monitor(feed, monkeypatch):
    m = await feed.start(baseline=False)
    transaction = feed.d.store.worker_transaction

    @asynccontextmanager
    async def interrupt(db):
        async with transaction(db):
            task = asyncio.current_task()
            event.listen(
                db.sync_session, "after_commit", lambda _: task.cancel(), once=True
            )
            yield

    base = 718371505648435205
    pinned = post(base - 1)
    pinned.is_pinned = True
    m.fetcher.fetch_user_dynamics.return_value = [pinned, post(base)], base - 1
    with monkeypatch.context() as patch:
        patch.setattr(feed.d.store, "worker_transaction", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await m._check_user_dynamic("100")
    async with feed.d.session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert (state.initialized, state.last_dynamic_id, state.pinned_dynamic_id) == (
            True,
            base,
            base - 1,
        )
    await poll(m, [pinned, post(base + 1)], base - 1)
    assert m.fetcher.fetch_user_dynamics.await_args.kwargs["after_id"] == base
    assert m.last_dynamic_ids["100"] == base + 1
    assert len(feed.posts) == 1
    assert str(base + 1) in feed.posts[0][2]
    await poll(m, [pinned, post(base + 1)], base - 1)
    assert len(feed.posts) == 1


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("video", [False, True])
async def test_late_timestamp_only_narrows_original_scope(feed, committed, video):
    now = utcnow()
    async with feed.d.session() as db, db.begin():
        db.add(
            PushSubscriptionState(
                source_plugin="dynamic_monitor",
                source_key="100",
                members={
                    "group:10001": "a" * 32,
                    "group:10002": "b" * 32,
                    "group:10003": "c" * 32,
                },
                joined_at={
                    f"group:{target}": (now - timedelta(seconds=age)).isoformat()
                    for target, age in [(10001, 600), (10002, 10), (10003, 600)]
                },
            )
        )
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    m = await feed.start(groups=["10001", "10002"])
    first = post(103, reliable=False, video=video)
    if committed:
        await poll(m, [first])
    else:

        async def interrupted(*args, on_page, **kwargs):
            await on_page([first])
            return None

        m.fetcher.fetch_user_dynamics.side_effect = interrupted
        assert not await m._check_user_dynamic("100")
        m.fetcher.fetch_user_dynamics.side_effect = None
    m.config.dynamic_monitor_mapping["100"].append("10003")
    current = post(103, age=60, video=video)
    current.title = current.body_text = "后续修改"
    await poll(m, [current])
    await poll(m, [post(103, age=1, video=video)])
    assert not feed.posts
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert "后续修改" not in row["summary"]
    await release(feed, row)
    assert [target for _, target, _ in feed.posts] == ["10001"]
    assert (await _api(feed.env, "summary"))["pending_count"] == 0


async def _dated_feed(feed, *, screenshots=False):
    now = utcnow()
    async with feed.d.session() as db, db.begin():
        db.add(
            PushSubscriptionState(
                source_plugin="dynamic_monitor",
                source_key="100",
                members={"group:10001": "a" * 32, "group:10002": "b" * 32},
                joined_at={
                    "group:10001": (now - timedelta(hours=1)).isoformat(),
                    "group:10002": (now - timedelta(seconds=30)).isoformat(),
                },
            )
        )
    m = await feed.start(
        baseline=False, groups=["10001", "10002"], screenshots=screenshots
    )
    await poll(m, [post(100)])
    return m


@pytest.mark.parametrize("first_age", [None, 1])
async def test_duplicate_rows_keep_earliest_time_and_first_body(feed, first_age):
    m = await _dated_feed(feed)
    m.fetcher = DynamicFetcher(object())

    def entry(pk, age, body):
        author = {"mid": 100, "name": "作者"}
        if age is not None:
            author["pub_ts"] = int(utcnow().timestamp()) - age
        return {
            "id_str": str(pk),
            "type": "DYNAMIC_TYPE_WORD",
            "modules": {
                "module_author": author,
                "module_dynamic": {"desc": {"text": body}},
            },
        }

    m.fetcher._fetch_user_dynamic_page = AsyncMock(
        side_effect=[
            {
                "items": [entry(103, first_age, "首份正文")],
                "has_more": True,
                "offset": "p2",
            },
            {
                "items": [
                    entry(103, 120, "后续正文"),
                    entry(103, 2, "第三份"),
                    entry(100, 600, "旧帖"),
                ],
                "has_more": False,
            },
        ]
    )
    assert await m._check_user_dynamic("100")
    await m._drain_pending_deliveries()
    assert not feed.posts
    (row,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, row)
    assert [p[1] for p in feed.posts] == ["10001"]
    assert "首份正文" in feed.posts[0][2] and "后续正文" not in feed.posts[0][2]


@pytest.mark.parametrize("manual", [False, True])
async def test_correction_while_rendering_withdraws_only_late_recipient(feed, manual):
    m = await _dated_feed(feed, screenshots=True)
    if not manual:
        now = utcnow()
        await feed.channels.record_channel_disconnected(
            "onebot", still_connected=False, at=now - timedelta(hours=2)
        )
        await feed.channels.record_channel_connected(
            "onebot", at=now - timedelta(hours=1)
        )
    rendering, resume = asyncio.Event(), asyncio.Event()

    async def screenshot(item):
        rendering.set()
        await resume.wait()
        return b"image"

    m._fetch_dynamic_screenshot = screenshot
    m.fetcher.fetch_user_dynamics.return_value = [post(103, video=True, age=2)], None
    assert await m._check_user_dynamic("100")
    if manual:
        (row,) = (await _api(feed.env, "queue"))["items"]
        releasing = asyncio.create_task(release(feed, row))
    try:
        await asyncio.wait_for(rendering.wait(), 4)
        m.fetcher.fetch_user_dynamics.return_value = [post(103, age=120)], None
        assert await m._check_user_dynamic("100")
    finally:
        resume.set()
        if manual:
            await asyncio.wait_for(releasing, 5)
        await m._drain_pending_deliveries()
    assert [p[1] for p in feed.posts] == ["10001"]


async def test_correction_fences_existing_permit_before_writer(feed, monkeypatch):
    m = await _dated_feed(feed)
    await poll(m, [post(103, reliable=False)])
    (old,) = (await _api(feed.env, "queue"))["items"]
    validate = m._handler.validate_before_release
    transaction = m._timeline.transaction
    checked, resume, writing, finish, retried = (asyncio.Event() for _ in range(5))
    valid = SubmissionPermit.valid
    allowed = []

    async def pause(*args, **kw):
        result = await validate(*args, **kw)
        async with feed.d.session() as db:
            reserved = await db.scalar(
                select(PushAttempt.id).filter_by(status="reserved")
            )
        if reserved and result.status == "valid":
            checked.set()
            await resume.wait()
        return result

    async def writer(*args, **kw):
        writing.set()
        await finish.wait()
        return await transaction(*args, **kw)

    def probe(permit, attempt):
        ok = valid(permit, attempt)
        if resume.is_set() and not finish.is_set():
            allowed.append(ok)
            retried.set()
        return ok

    monkeypatch.setattr(m._handler, "validate_before_release", pause)
    monkeypatch.setattr(SubmissionPermit, "valid", probe)
    batch = await _api(feed.env, "queue/release", {"items": [_selection(old)]})
    try:
        await asyncio.wait_for(checked.wait(), 4)
        monkeypatch.setattr(m._timeline, "transaction", writer)
        m.fetcher.fetch_user_dynamics.return_value = [post(103, age=120)], None
        checking = asyncio.create_task(m._check_user_dynamic("100"))
        await asyncio.wait_for(writing.wait(), 4)
        resume.set()
        await asyncio.wait_for(retried.wait(), 4)
    finally:
        resume.set()
        finish.set()
    assert await checking
    await asyncio.wait_for(feed.d.wait_for_batch(batch["batch"]["id"]), 5)
    assert allowed and not any(allowed)
    assert [p[1] for p in feed.posts] == ["10001"]


async def test_unchanged_repeat_keeps_permit_and_skips_writer(feed, monkeypatch):
    m = await _dated_feed(feed)
    await poll(m, [post(103, reliable=False)])
    earlier = post(103, age=120)
    await poll(m, [earlier])
    (queued,) = (await _api(feed.env, "queue"))["items"]
    item = await feed.d.store.get_item(queued["id"])
    eligible = next(t for t in item.targets if t.target_id == "10001")
    permit = SubmissionPermit(1, item, eligible, 1, watch_policy=False)
    await permit.begin()
    writes = AsyncMock(wraps=m._timeline.transaction)
    monkeypatch.setattr(m._timeline, "transaction", writes)
    await poll(m, [earlier, post(103, age=80)])
    writes.assert_not_awaited()
    assert permit.take(1)
    await release(feed, queued)
    assert [p[1] for p in feed.posts] == ["10001"]


@pytest.mark.parametrize("hold", ["onebot", "official_qq", "deadline", "tighten"])
async def test_corrected_auto_rights_before_worker_start(feed, qq, hold):
    await _patch(feed.env, {TIMEOUT: 1 if hold == "deadline" else 0})
    m = await feed.start(groups=["10001", "OPEN_A"])
    now = utcnow()
    for channel in ("onebot", "official_qq"):
        await feed.channels.record_channel_disconnected(
            channel, still_connected=False, at=now - timedelta(hours=2)
        )
        lag = 30 if hold == channel else 3600
        await feed.channels.record_channel_connected(
            channel, at=now - timedelta(seconds=lag)
        )

    async with m._delivery_locks["100"]:
        for age in [1, 120]:
            m.fetcher.fetch_user_dynamics.return_value = (
                [post(201, age=age, video=True)],
                None,
            )
            assert await m._check_user_dynamic("100")
        if hold == "tighten":
            await _patch(feed.env, {TIMEOUT: 1})
    await m._drain_pending_deliveries()
    assert (len(feed.posts), len(qq[3])) == (
        int(hold == "official_qq"),
        int(hold == "onebot"),
    )
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["enqueue_reason"] == (
        "online_timeout" if hold in ("deadline", "tighten") else "offline_backlog"
    )
    await release(feed, row)
    assert len(feed.posts) == len(qq[3]) == 1


async def test_corrected_cutoff_never_extends_on_relaxation(feed):
    from shared.db.models import PushDispatchJob
    from shared.push.types import ensure_utc, from_unix_timestamp

    await _patch(feed.env, {TIMEOUT: 10})
    m = await feed.start()
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    async with m._delivery_locks["100"]:
        for age in [2, 60, 120]:
            item = post(201, age=age)
            m.fetcher.fetch_user_dynamics.return_value = [item], None
            assert await m._check_user_dynamic("100")
            async with feed.d.session() as db:
                cutoff = await db.scalar(select(PushDispatchJob.auto_deadline_at))
            assert ensure_utc(cutoff) == from_unix_timestamp(
                item.timestamp
            ) + timedelta(minutes=10)
            if age == 60:
                await _patch(feed.env, {TIMEOUT: 0})
    await m._drain_pending_deliveries()
    assert len(feed.posts) == 1


@pytest.mark.parametrize("restart", [True, False])
async def test_failed_correction_survives_until_commit_before_release(
    feed, monkeypatch, restart
):
    m = await _dated_feed(feed)
    await poll(m, [post(103, reliable=False)])
    (old,) = (await _api(feed.env, "queue"))["items"]
    store = feed.d.store
    enqueue = store.enqueue

    async def fail(*args, **kw):
        await enqueue(*args, **kw)
        raise RuntimeError("rollback after narrowing")

    with monkeypatch.context() as patch:
        patch.setattr(store, "enqueue", fail)
        m.fetcher.fetch_user_dynamics.return_value = [post(103, age=120)], None
        assert not await m._check_user_dynamic("100")
        if not restart:
            await release(feed, old)
            assert not feed.posts

    if restart:
        m = await feed.start(groups=["10001", "10002"])
    else:
        await poll(m, [])
    (current,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, current)
    assert [p[1] for p in feed.posts] == ["10001"]
    assert not feed.d.publications.pending("100")


@pytest.mark.parametrize("fault", ["rollback", "cancel", "lost_reply"])
@pytest.mark.parametrize("video", [False, True])
async def test_capture_correction_survives_interruption_and_monitor_reload(
    feed, monkeypatch, fault, video
):
    m = await _dated_feed(feed)
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=1)
    )
    await feed.channels.record_channel_connected(
        "onebot", at=now - timedelta(seconds=20)
    )
    first = post(103, age=1, video=video)

    async def partial(*args, on_page, **kwargs):
        await on_page([first])
        return None

    m.fetcher.fetch_user_dynamics.side_effect = partial
    assert not await m._check_user_dynamic("100")
    m.fetcher.fetch_user_dynamics.side_effect = None
    original = m._timeline.transaction
    interrupted = []

    async def fail(uid, generation, apply):
        async def intercept(db):
            result = await apply(db)
            if any(isinstance(row, DynamicTimelineCapture) for row in db.dirty):
                await db.flush()
                interrupted.append(True)
                if fault == "cancel":
                    raise asyncio.CancelledError
                if fault == "rollback":
                    raise OSError("temporary write failure")

                def lost(_):
                    raise ConnectionError("acknowledgement lost")

                event.listen(db.sync_session, "after_commit", lost, once=True)
            return result

        return await original(uid, generation, intercept)

    with monkeypatch.context() as patch:
        patch.setattr(m._timeline, "transaction", fail)
        m.fetcher.fetch_user_dynamics.return_value = (
            [post(103, age=120, video=video)],
            None,
        )
        if fault == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await m._check_user_dynamic("100")
        else:
            assert not await m._check_user_dynamic("100")
    assert interrupted == [True] and m.last_dynamic_ids["100"] == 100
    m = await feed.start(groups=["10001", "10002", "10003"])
    # The missing post may no longer appear on the first page.
    await poll(m, [post(100, age=600)])
    assert not feed.posts and m.last_dynamic_ids["100"] == 103
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["event_type"] == ("video" if video else "dynamic")
    await release(feed, row)
    assert [p[1] for p in feed.posts] == ["10001"]
    assert not feed.d.publications.pending("100")
    assert not feed.d.publications.uncommitted_pages


async def test_first_capture_rollback_cannot_promote_unknown_snapshot(
    feed, monkeypatch
):
    m = await feed.start()
    original = feed.d.store.worker_transaction

    @asynccontextmanager
    async def rollback(db):
        async with original(db):
            yield
            await db.flush()
            raise OSError("abort first insert")

    first = post(103, reliable=False)
    first.title = first.body_text = "首次正文"
    with monkeypatch.context() as patch:
        patch.setattr(feed.d.store, "worker_transaction", rollback)
        m.fetcher.fetch_user_dynamics.return_value = [first], None
        assert not await m._check_user_dynamic("100")
    m = await feed.start(groups=["10001", "10002"])
    await poll(m, [post(103)])
    assert not feed.posts
    (row,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, row)
    assert len(feed.posts) == 1 and feed.posts[0][1] == "10001"
    assert "首次正文" in feed.posts[0][2]
    assert not feed.d.publications.uncommitted_pages


@pytest.mark.parametrize("fault", ["cancel_read", "rollback_write"])
async def test_mixed_page_keeps_every_first_snapshot_before_old_post_work(
    feed, monkeypatch, fault
):
    from shared.push import publications
    from shared.push.subscriptions import update_subscriptions

    m = await feed.start()
    await poll(m, [post(100, reliable=False)])
    first = post(101, reliable=False)
    first.title = first.body_text = "初次正文"
    video = post(102, video=True, reliable=False)
    video.title = "初次投稿"
    m.fetcher.fetch_user_dynamics.return_value = (
        [video, first, post(101), post(100, age=600)],
        None,
    )
    entered, resume = asyncio.Event(), asyncio.Event()
    compare = publications.earlier_dynamic_publications
    enqueue = feed.d.store.enqueue

    async def hold_read(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await compare(*args, **kwargs)

    async def fail_write(request, **kwargs):
        await enqueue(request, **kwargs)
        assert request.event_id == "100"
        entered.set()
        await resume.wait()
        raise OSError("roll back correction of the previous post")

    with monkeypatch.context() as patch:
        if fault == "cancel_read":
            patch.setattr(publications, "earlier_dynamic_publications", hold_read)
        else:
            patch.setattr(feed.d.store, "enqueue", fail_write)
        checking = asyncio.create_task(m._check_user_dynamic("100"))
        try:
            await asyncio.wait_for(entered.wait(), 4)
            first.title = first.body_text = video.title = "后续修改"
            first.timestamp_from_api = True
            m.config.dynamic_at_all["100"] = True
            if fault == "cancel_read":
                checking.cancel()
        finally:
            resume.set()
        if fault == "cancel_read":
            with pytest.raises(asyncio.CancelledError):
                await checking
        else:
            assert not await checking

    assert m.last_dynamic_ids["100"] == 100
    saved = {
        key: json.loads(raw)
        for key, raw in feed.d.publications.uncommitted_pages["100"].items()
    }
    assert set(saved) == {"101", "102"}
    for data in saved.values():
        assert not data["dynamic"]["timestamp_from_api"] and not data["at_all"]
        assert data["context"]["members"] == [["group:10001", ""]]
        assert data["context"]["epochs"]
    async with feed.d.session() as db, db.begin():
        await update_subscriptions(
            db,
            "dynamic_monitor",
            "100",
            {("group", "10001"), ("group", "10002")},
            previous={("group", "10001")},
        )
    m = await feed.start(groups=["10001", "10002"])
    # 101 now has a trusted timestamp, 102 has fallen off the feed.
    await poll(m, [post(103, reliable=False), post(101), post(100, age=600)])
    assert m.last_dynamic_ids["100"] == 103 and not feed.posts
    rows = (await _api(feed.env, "queue"))["items"]
    assert sorted(r["event_id"] for r in rows) == ["100", "101", "102", "103"]
    by_id = {r["event_id"]: r for r in rows}
    for key, body in (("101", "初次正文"), ("102", "初次投稿")):
        assert body in by_id[key]["summary"]
        assert [t["target_id"] for t in by_id[key]["targets"]] == ["10001"]
    await release(feed, by_id["101"], by_id["102"])
    assert [p[1] for p in feed.posts] == ["10001", "10001"]
    assert not feed.d.publications.uncommitted_pages
