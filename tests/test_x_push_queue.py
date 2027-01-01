"""X timeline -> dispatcher -> admin -> local OneBot / official QQ peers."""

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from test_dynamic_push_queue import (
    api_env as api_env,
)
from test_dynamic_push_queue import (
    feed as feed,
)
from test_dynamic_push_queue import (
    plugin as plugin,
)
from test_dynamic_push_queue import (
    qq as qq,
)
from test_dynamic_push_queue import (
    release,
)
from test_push_admin_contract import _api

from admin.api.v1 import targets
from shared.config import shared_media
from shared.db.defaults import utcnow
from shared.db.models import XMonitorState, XTarget, XTargetGroup, XTimelineCapture
from shared.notify.x_delivery import ROSTER_PREFIX
from utils.x_api import XApiClient
from utils.x_api.models import TweetItem, TweetMediaItem, XUser


def tweet(tid, age=600, text=None):
    return TweetItem(
        str(tid),
        text or f"首份推文{tid}",
        (utcnow() - timedelta(seconds=age)).isoformat(),
        "alice",
        "作者",
        f"https://x.com/alice/status/{tid}",
        author_id="42",
    )


async def start_x(feed, plugin, groups=("10001",), users=(), baseline=True):
    mod = plugin("x_monitor", "x_monitor")
    plugin("x_monitor").get_session = feed.d.session
    m = mod.XMonitor(
        mod.Config(
            x_monitor_mapping={"alice": list(groups)},
            x_monitor_user_mapping={"alice": list(users)},
            x_user_ids={"alice": "42"},
        ),
        dispatcher=feed.d,
    )
    m.session = SimpleNamespace(closed=False, close=AsyncMock())
    m.client = XApiClient(m.session, "test")
    m.client.fetch_user_tweets = AsyncMock(return_value=[tweet(100)])
    m.sender = mod.XSender()
    m.is_running = True
    await m._load_persisted_states()
    await m._connect_queue()
    if baseline and not m.initialized_usernames["alice"]:
        assert await m._check_user_tweets("alice")
    return m


async def scan(m, *posts):
    m.client.fetch_user_tweets.return_value = list(posts)
    assert await m._check_user_tweets("alice")
    await asyncio.wait_for(m._drain_pending_deliveries(), 6)


async def test_missing_bearer_pauses_polling_until_reload(feed, plugin, monkeypatch):
    mod = plugin("x_monitor", "x_monitor")
    monkeypatch.setattr(plugin("x_monitor"), "get_session", feed.d.session)
    config = mod.Config(
        x_monitor_mapping={"alice": ["10001"], "bob": ["10002"]},
        x_user_ids={"alice": "42", "bob": "43"},
    )
    monkeypatch.setattr(mod.Config, "from_service", lambda: config)
    warnings = []
    monkeypatch.setattr(mod.logger, "warning", lambda msg, *args: warnings.append(msg))
    m = mod.XMonitor(config, dispatcher=feed.d)
    try:
        await m.init_resources()
        m.is_running = True
        await m._check_all_targets()
        await m._check_next_target()
        await m._check_next_target()
        assert len(warnings) == 1 and "未配置 Bearer Token" in warnings[0]
        assert m.checks_total == 0 and m.last_check_at is None

        config = config.model_copy(update={"x_api_bearer": "test"})
        await m.reload_config()
        m.client.fetch_user_tweets = AsyncMock(return_value=[tweet(100)])
        await m._check_next_target()
        m.client.fetch_user_tweets.assert_awaited_once()
        assert m.last_tweet_ids["alice"] == "100"

        config = config.model_copy(update={"x_api_bearer": ""})
        await m.reload_config()
        await m.reload_config()
        await m._check_all_targets()
        assert len(warnings) == 2 and "未配置 Bearer Token" in warnings[1]
        assert m.checks_total == 1 and m.last_tweet_ids["alice"] == "100"
        assert (await m.run_manual_check(["alice"]))["failed"] == ["alice"]
    finally:
        await m._cleanup_resources()


async def test_mixed_recovery_deletion_and_new_subscription(feed, plugin):
    m = await start_x(feed, plugin)
    await scan(m, tweet(102, 0), tweet(101))
    assert len(feed.posts) == 1 and "102" in feed.posts[0][2]
    m = await start_x(feed, plugin, ["10001", "10002"])
    m.client.get_tweet_by_id = AsyncMock(side_effect=AssertionError)
    await scan(m)
    (row,) = (await _api(feed.env, "queue?category=x_tweet"))["items"]
    assert row["event_id"] == "101" and row["handler_available"]
    await release(feed, row)
    assert [p[1] for p in feed.posts] == [
        "10001",
        "10001",
    ] and "首份推文101" in feed.posts[-1][2]
    m.client.get_tweet_by_id.assert_not_called()


@pytest.mark.parametrize("failure", ["later_page", "rollback"])
async def test_incomplete_catchup(feed, plugin, monkeypatch, failure):
    m = await start_x(feed, plugin)

    def raw(i):
        t = tweet(i)
        return dict(id=t.id, text=t.text, created_at=t.created_at)

    m.client = XApiClient(object(), "test")
    m.client._get_user_timeline_page = AsyncMock(
        side_effect=[
            {
                "data": [raw(103), raw(102)],
                "meta": {"next_token": "next"} if failure == "later_page" else {},
            },
            None,
        ]
    )
    stage = feed.d.stage_event

    async def fail(*a, **kw):
        await stage(*a, **kw)
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch:
        if failure == "rollback":
            patch.setattr(feed.d, "stage_event", fail)
        assert not await m._check_user_tweets("alice")
    async with feed.d.session() as db:
        assert (await db.get(XMonitorState, "alice")).last_tweet_id == "100"
        assert set(await db.scalars(select(XTimelineCapture.tweet_id))) == {
            "102",
            "103",
        }
    m = await start_x(feed, plugin, ["10001", "10002"])
    await scan(m, tweet(101), tweet(102, text="新正文"))
    rows = (await _api(feed.env, "queue"))["items"]
    assert len(rows) == 3 and m.last_tweet_ids["alice"] == "103" and not feed.posts
    await release(feed, next(r for r in rows if r["event_id"] == "102"))
    assert len(feed.posts) == 1 and "首份推文102" in feed.posts[0][2]


async def test_channel_and_legacy(feed, plugin, qq):
    async with feed.d.session() as db, db.begin():
        db.add(
            XMonitorState(
                username="alice",
                initialized=True,
                last_tweet_id="100",
                pending_tweet_id="101",
                pending_group_ids="10001",
                pending_user_ids="",
            )
        )
    m = await start_x(feed, plugin, ["10001", "OPEN_A"])
    m.client.get_tweet_by_id = AsyncMock(return_value=tweet(101))
    (legacy,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, legacy)
    assert len(feed.posts) == 1 and not qq[3]
    when = utcnow() - timedelta(hours=1)
    await feed.channels.record_channel_disconnected(
        "official_qq", still_connected=False, at=when - timedelta(hours=1)
    )
    await feed.channels.record_channel_connected("official_qq", at=when)
    await scan(m, tweet(102, 120))
    assert len(qq[3]) == 1
    (partial,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, partial)
    assert len(feed.posts) == 2 and len(qq[3]) == 1


@pytest.mark.parametrize("missing", [False, True])
async def test_retained_media_and_full_text_after_delete(
    feed, plugin, monkeypatch, missing
):
    handler = plugin("x_monitor", "push_handler")

    async def archive(session, post, directory):
        if not missing:
            target = directory / "first.png"
            target.write_bytes(b"saved image")
            post.media_items[0].file_path = target
        return []

    monkeypatch.setattr(handler, "materialize_tweet_media", archive)
    m = await start_x(feed, plugin)
    body = "历史推文" + "很好" * 180
    t = tweet(201, text=body)
    t.media_items = [TweetMediaItem("image", "https://media.invalid/one.png")]
    await scan(m, t)
    (old,) = (await _api(feed.env, "queue"))["items"]
    assert old["tweet_text"] == body and old["media_status"] == (
        "degraded" if missing else "available"
    )
    assert "media.invalid" not in str(old)
    m = await start_x(feed, plugin)
    m.client.get_tweet_by_id = AsyncMock(side_effect=AssertionError)
    m.config.message_templates.push = "替换模板"
    await release(feed, old)
    m.client.get_tweet_by_id.assert_not_called()
    assert len(feed.posts) == 1 and body in feed.posts[0][2]
    assert ("CQ:image" in feed.posts[0][2]) is not missing


async def test_page_cap_orders_and_freezes_first_capture(feed, plugin):
    m = await start_x(feed, plugin)
    client = XApiClient(object(), "test")
    request = client.fetch_user_tweets
    client.fetch_user_tweets = lambda *args, **kw: request(*args, max_pages=1, **kw)
    client._get_user_timeline_page = AsyncMock(
        side_effect=[
            {
                "data": [
                    {"id": "104", "text": "首次"},
                    {"id": "103", "text": "第二条"},
                ],
                "meta": {"next_token": "n"},
            },
            {"errors": [{"message": "retry"}], "meta": {}},
            {"data": [{"id": "102", "text": "第三条"}], "meta": {}},
        ]
    )
    m.client = client
    assert await m._check_user_tweets("alice")
    assert not await m._check_user_tweets("alice")
    assert m.last_tweet_ids["alice"] == "100"
    assert await m._check_user_tweets("alice")
    await m._drain_pending_deliveries()
    assert client._get_user_timeline_page.await_args.args[1]["until_id"] == "103"
    rows = (await _api(feed.env, "queue"))["items"]
    assert (
        sorted(r["event_id"] for r in rows) == ["102", "103", "104"] and not feed.posts
    )


async def test_retired_recipient_and_unknown_first_time(feed, plugin, monkeypatch):
    from shared.push.subscriptions import update_subscriptions

    m = await start_x(feed, plugin, ["10001", "10002"])
    first = tweet(103, text="未知时间")
    first.created_at = ""

    async def partial(*args, on_page, **kw):
        await on_page([first])
        return None

    m.client.fetch_user_tweets.side_effect = partial
    assert not await m._check_user_tweets("alice")
    prev = {("group", "10001"), ("group", "10002")}
    for groups in (["10002"], ["10001", "10002", "10003"]):
        async with feed.d.session() as db, db.begin():
            new = {("group", g) for g in groups}
            await update_subscriptions(db, "x_monitor", "alice", new, previous=prev)
            prev = new
    m = await start_x(feed, plugin, groups)
    await scan(m, tweet(103, 0))
    assert not feed.posts
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["tweet_text"] == "未知时间"
    await release(feed, row)
    assert [r[1] for r in feed.posts] == ["10002"]


async def test_official_prefix_progress_survives_reconnect(
    feed, plugin, qq, monkeypatch
):
    m = await start_x(feed, plugin, ["OPEN_A"])
    m.config.x_at_all["alice"] = True
    peer = qq[1][0].adapter
    send = peer.request

    async def disconnect(req):
        result = await send(req)
        if req.url.path.endswith("/messages"):
            await feed.channels.record_channel_disconnected(
                "official_qq", still_connected=False
            )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(peer, "request", disconnect)
        await scan(m, tweet(103, 0))
    assert len(qq[3]) == 1
    await feed.channels.record_channel_connected("official_qq")
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["targets"][0]["part_progress"] == 1
    await release(feed, row)
    assert len(qq[3]) == 2 and not (await _api(feed.env, "queue"))["items"]


async def test_new_binding_cannot_adopt_earlier_pages_or_block_new_posts(
    feed, plugin, monkeypatch
):
    m = await start_x(feed, plugin)
    with monkeypatch.context() as patch:
        patch.setattr(
            feed.d, "stage_event", AsyncMock(side_effect=RuntimeError("rollback"))
        )
        m.client.fetch_user_tweets.return_value = [tweet(251, 0)]
        assert not await m._check_user_tweets("alice")
    m.config.x_user_ids["alice"] = "77"
    await scan(m, tweet(152, 0))
    assert len(feed.posts) == 1 and "152" in feed.posts[0][2]
    (old,) = (await _api(feed.env, "queue"))["items"]
    assert old["event_id"] == "251" and old["tweet_text"] == "首份推文251"
    assert old["enqueue_reason"] == "x_account_changed"
    await release(feed, old)
    assert len(feed.posts) == 1
    assert m.last_tweet_ids["alice"] == "152"


@pytest.mark.parametrize("count", [1, 5])
async def test_stop_while_downloading_clears_finished_tasks(
    feed, plugin, monkeypatch, count
):
    m = await start_x(feed, plugin)
    downloading = asyncio.Event()
    started = []

    async def stall(session, post, directory):
        started.append(post.id)
        if len(started) == min(count, 2):
            downloading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        plugin("x_monitor", "push_handler"), "materialize_tweet_media", stall
    )
    monkeypatch.setattr(
        plugin("x_monitor", "x_monitor"), "remove_poll_job", lambda: None
    )
    items = [tweet(201 + i) for i in range(count)]
    for item in items:
        item.media_items = [
            TweetMediaItem("video", f"https://media.invalid/{item.id}.mp4")
        ]
    m.client.fetch_user_tweets.return_value = items[::-1]
    assert await m._check_user_tweets("alice")
    await asyncio.wait_for(downloading.wait(), 4)
    # A busy loop cannot be interrupted by asyncio.wait_for. Count
    # synchronous waits on an already finished task as a hard guard.
    gather = asyncio.gather
    seen = set()

    def bounded(*tasks, **kwargs):
        for task in tasks:
            if task in m._delivery_tasks and task.done():
                assert task not in seen
                seen.add(task)
        return gather(*tasks, **kwargs)

    monkeypatch.setattr(asyncio, "gather", bounded)
    await asyncio.wait_for(m.stop_monitoring(), 5)
    assert len(started) == min(count, 2)
    assert not m._delivery_tasks and not m._handler.downloads and not feed.posts
    assert feed.d.get_handler("x_monitor") is None


async def setup_monitor(feed, plugin, monkeypatch, user_id):
    mod = plugin("x_monitor", "x_monitor")
    monkeypatch.setattr(mod, "get_session", feed.d.session)
    monkeypatch.setattr(targets, "get_session", feed.d.session)
    async with feed.d.session() as db, db.begin():
        target = XTarget(
            username="alice",
            user_id=user_id,
            name="Alice",
            groups=[XTargetGroup(group_id="10001")],
        )
        db.add(target)
        await db.flush()
        pk = target.id
    await feed.env["cfg"].load()
    m = await start_x(feed, plugin, baseline=False)
    await m.reload_config()
    assert m.config.x_user_ids.get("alice") == user_id

    async def reload_monitor(snapshot):
        await m.reload_config()

    feed.env["cfg"].register_reload_callback(reload_monitor)
    return pk, m


async def test_x_proxy_save_reports_pending_then_retries_same_config(
    feed, plugin, monkeypatch
):
    from admin.api.v1 import proxies, settings
    from admin.schemas.proxies import ProxyCreate, ProxyPatch
    from admin.schemas.settings import SettingsUpdateRequest
    from admin.services import monitor_bridge

    mod = plugin("x_monitor", "x_monitor")
    _, m = await setup_monitor(feed, plugin, monkeypatch, "42")
    monkeypatch.setattr(monitor_bridge, "get_x_monitor_instance", lambda: m)
    saved = await proxies.create_proxy(
        ProxyCreate(name="test", scheme="http", host="proxy.test", port=8080), None
    )
    old = m.session
    ready = SimpleNamespace(closed=False, close=AsyncMock())
    replacement = SimpleNamespace(closed=False, close=AsyncMock())
    create = Mock(side_effect=[ValueError("unavailable"), ready, replacement])
    monkeypatch.setattr(mod, "create_session", create)
    choice = SettingsUpdateRequest(x_proxy_id=saved.id, x_api_bearer="test")
    first = await settings.update_settings(choice, None)
    assert first.x_proxy_id == saved.id and first.x_monitor_session_pending
    assert (await settings.get_settings(None)).x_monitor_session_pending
    old.close.assert_awaited_once()
    assert m.client is None and m.session is None and m._target_ids() == []
    assert await m._check_user_tweets("alice") is False

    second = await settings.reapply_x_monitor(None)
    assert not second.x_monitor_session_pending
    assert m.client.session is ready and m._target_ids() == ["alice"]
    assert create.call_count == 2
    await m.reload_config()
    assert create.call_count == 2

    ready.closed = True
    assert m._target_ids() == []
    refreshed = await proxies.update_proxy(ProxyPatch(name="renamed"), None, saved.id)
    assert not refreshed.x_monitor_session_pending
    assert m.client.session is replacement
    assert create.call_count == 3


@pytest.mark.parametrize("switch_to_direct", [False, True])
async def test_x_monitor_retry_does_not_restore_another_tabs_old_proxy(
    feed, plugin, monkeypatch, switch_to_direct
):
    from admin.api.v1 import proxies, settings
    from admin.schemas.proxies import ProxyCreate
    from admin.schemas.settings import SettingsUpdateRequest
    from admin.services import monitor_bridge

    mod = plugin("x_monitor", "x_monitor")
    _, monitor = await setup_monitor(feed, plugin, monkeypatch, "42")
    monkeypatch.setattr(monitor_bridge, "get_x_monitor_instance", lambda: monitor)
    old, new = [
        await proxies.create_proxy(
            ProxyCreate(name=key, scheme="http", host=f"{key}.test", port=8080), None
        )
        for key in ("old", "new")
    ]
    ready = SimpleNamespace(closed=False, close=AsyncMock())
    create = Mock(side_effect=[ValueError("unavailable"), ready])
    monkeypatch.setattr(mod, "create_session", create)
    stale = await settings.update_settings(
        SettingsUpdateRequest(x_proxy_id=old.id), None
    )
    assert stale.x_monitor_session_pending and stale.x_proxy_id == old.id

    # 另一页保存的设置可能已经生效，也可能刚提交、尚未完成重载。
    selected = "" if switch_to_direct else new.id
    cfg = feed.env["cfg"]
    await cfg.set_settings({"x_proxy_id": selected})
    if switch_to_direct:
        await cfg.reload()
    response = await feed.env["client"].post(
        "/api/v1/settings/x-monitor/reapply", headers=feed.env["admin_headers"]
    )
    assert response.status_code == 200
    assert response.json()["x_proxy_id"] == selected
    assert not response.json()["x_monitor_session_pending"]
    assert await cfg.get_setting("x_proxy_id") == selected
    assert monitor.client.session is ready and create.call_count == 2
    assert create.call_args.args[0] == cfg.get_snapshot().x_proxy
    ready.close.assert_not_awaited()


@pytest.mark.parametrize("restart", [False, True])
async def test_new_recipient_never_receives_older_page_without_clock(
    feed, plugin, monkeypatch, restart
):
    pk, m = await setup_monitor(feed, plugin, monkeypatch, "42")
    assert await m._check_user_tweets("alice")
    t = tweet(103)
    client = XApiClient(object(), "test")
    fetch = client.fetch_user_tweets
    client.fetch_user_tweets = lambda *a, **kw: fetch(*a, max_pages=1, **kw)
    client._get_user_timeline_page = AsyncMock(
        side_effect=[
            {
                "data": [{"id": "103", "text": "first", "created_at": t.created_at}],
                "meta": {"next_token": "n"},
            },
            {
                "data": [{"id": "102", "text": "before-join"}],
                "meta": {"result_count": 1},
            },
        ]
    )
    m.client = client
    assert await m._check_user_tweets("alice")
    assert m.last_tweet_ids["alice"] == "100"
    await targets.update_x_target(
        pk, targets.XTargetUpdate(group_ids=["10001", "10002"]), None
    )
    assert set(m.config.x_monitor_mapping["alice"]) == {"10001", "10002"}
    if restart:
        m = await start_x(feed, plugin, ["10001", "10002"])
        missing = tweet(102, text="before-join")
        missing.created_at = ""
        await scan(m, tweet(104, 0), missing)
        assert sorted(p[1] for p in feed.posts) == ["10001", "10002"]
        feed.posts.clear()
    else:
        assert await m._check_user_tweets("alice")
        assert client._get_user_timeline_page.await_args.args[1]["until_id"] == "103"
    await m._drain_pending_deliveries()
    rows = (await _api(feed.env, "queue"))["items"]
    assert len(rows) == 2 and not feed.posts
    row = next(r for r in rows if r["event_id"] == "102")
    await release(feed, row)
    assert sorted(p[1] for p in feed.posts if "before-join" in p[2]) == ["10001"]


async def test_late_lookup_cannot_overwrite_admin_rebinding(feed, plugin, monkeypatch):
    pk, m = await setup_monitor(feed, plugin, monkeypatch, None)
    monkeypatch.setattr(
        targets, "resolve_x_user", AsyncMock(return_value=XUser("77", "alice", "New"))
    )

    async def old_reply(*args, **kwargs):
        updated = await targets.refresh_x_target_profile(pk, None)
        assert updated.x_user_id == m.config.x_user_ids["alice"] == "77"
        async with feed.d.session() as db:
            assert (await db.get(XTarget, pk)).user_id == "77"
        return XUser("42", "alice", "Old")

    m.client.get_user_by_username = AsyncMock(side_effect=old_reply)
    await m._check_user_tweets("alice")  # Initial baseline, lookup overlaps Admin.

    async def lookup_by_id(uid, **kw):
        return [tweet(102, 0, text="former-owner")] if uid == "42" else []

    m.client.fetch_user_tweets.side_effect = lookup_by_id
    assert await m._check_user_tweets("alice")
    await m._drain_pending_deliveries()
    async with feed.d.session() as db:
        stored = (await db.get(XTarget, pk)).user_id
    actual = (
        stored,
        m.config.x_user_ids["alice"],
        m.client.fetch_user_tweets.await_args.args[0],
        [p[1] for p in feed.posts if "former-owner" in p[2]],
    )
    assert actual == ("77", "77", "77", [])


def mock_media(plugin, monkeypatch, tmp_path, shared):
    handler = plugin("x_monitor", "push_handler")

    async def archive(session, post, directory):
        for part in post.media_items:
            video = directory / "clip.mp4"
            video.write_bytes(b"sample video")
            part.file_path = video

    monkeypatch.setattr(handler, "materialize_tweet_media", archive)
    monkeypatch.setattr(shared_media, "_DEFAULT", tmp_path / "default-shared")
    monkeypatch.setattr(
        handler,
        "get_config_service",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(link_parser_shared_media_dir=shared)
        ),
    )


@pytest.mark.parametrize("explicit", [False, True])
async def test_shared_video(feed, plugin, monkeypatch, tmp_path, explicit):
    shared = str(tmp_path / "explicit-shared") if explicit else ""
    mock_media(plugin, monkeypatch, tmp_path, shared)
    m = await start_x(feed, plugin)
    t = tweet(201)
    t.media_items = [TweetMediaItem("video", "https://media.invalid/video.mp4")]
    await scan(m, t)
    (row,) = (await _api(feed.env, "queue"))["items"]
    paths = []
    original = feed.bot.send_group_msg

    async def check(**kwargs):
        for seg in kwargs["message"]:
            if seg.type == "video":
                path = Path.from_uri(seg.data["file"])
                assert path.is_file()
                paths.append(path)
                if path.parent != shared_media.resolve_shared_media_dir(shared):
                    from shared.adapter.outbound import OneBotActionFailed

                    raise OneBotActionFailed(
                        status="failed",
                        retcode=1200,
                        message="video outside mounted directory",
                    )
        return await original(**kwargs)

    feed.bot.send_group_msg = check
    await release(feed, row)
    assert len(paths) == 1, (feed.posts, (await _api(feed.env, "queue"))["items"])
    after = (await _api(feed.env, "queue"))["items"]
    assert paths[0].parent == shared_media.resolve_shared_media_dir(shared), (
        paths,
        feed.posts,
        [
            (r["targets"][0]["part_progress"], r["targets"][0]["total_parts"])
            for r in after
        ],
    )
    assert not paths[0].exists()


@pytest.mark.parametrize("old_prefix", [False, True])
async def test_legacy_resume_after_new_admission(
    feed, plugin, monkeypatch, tmp_path, old_prefix
):
    mock_media(plugin, monkeypatch, tmp_path, str(tmp_path / "shared"))
    t = tweet(101)
    clip = tmp_path / "sample.mp4"
    clip.write_bytes(b"sample video")
    t.media_items = [TweetMediaItem("video", "https://media.invalid/video.mp4", clip)]
    sender = plugin("x_monitor", "sender").XSender()
    fp = sender.plan_fingerprint(
        sender.build_tweet_message(t), at_all_enabled=old_prefix
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            XMonitorState(
                username="alice",
                initialized=True,
                last_tweet_id="100",
                pending_tweet_id="101#" + ROSTER_PREFIX + fp,
                pending_group_ids="10001",
                pending_user_ids="",
            )
        )
    m = await start_x(feed, plugin, ["10001"])
    m.client.get_tweet_by_id = AsyncMock(return_value=t)
    (row,) = (await _api(feed.env, "queue"))["items"]
    send = feed.bot.send_group_msg

    async def disconnect(**kwargs):
        result = await send(**kwargs)
        await feed.channels.record_channel_disconnected("onebot", still_connected=False)
        return result

    feed.bot.send_group_msg = disconnect
    await release(feed, row, at_all=False)
    assert len(feed.posts) == 1 and "首份推文" in feed.posts[0][2], feed.posts
    feed.bot.send_group_msg = send
    await feed.channels.record_channel_connected("onebot")
    m = await start_x(feed, plugin, ["10001", "10002"])
    m.config.message_templates.push = "替换模板"
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["targets"][0]["part_progress"] == 1, row
    await release(feed, row, at_all=False)
    after = (await _api(feed.env, "queue"))["items"]
    assert (
        len(feed.posts) == 3
        and "CQ:video" in feed.posts[1][2]
        and feed.posts[2][2].strip() == t.url
    ), (
        feed.posts,
        [
            (
                r["status_reason"],
                r["targets"][0]["part_progress"],
                r["targets"][0]["total_parts"],
            )
            for r in after
        ],
    )


@pytest.mark.parametrize("media_first", [False, True])
async def test_legacy_new_qq_cursor(
    feed, plugin, qq, monkeypatch, tmp_path, media_first
):
    from nonebot.drivers import Response

    mock_media(plugin, monkeypatch, tmp_path, str(tmp_path / "shared"))
    t = tweet(101)
    photo = tmp_path / "sample.jpg"
    photo.write_bytes(b"sample video")
    t.media_items = [TweetMediaItem("image", "https://media.invalid/photo.jpg", photo)]
    template = "{media}{text}" if media_first else "{text}{media}"
    sender = plugin("x_monitor", "sender").XSender()
    sender.templates.push = template
    fp = sender.plan_fingerprint(sender.build_tweet_message(t), at_all_enabled=True)
    async with feed.d.session() as db, db.begin():
        db.add(
            XMonitorState(
                username="alice",
                initialized=True,
                last_tweet_id="100",
                pending_tweet_id="101#" + ROSTER_PREFIX + fp,
                pending_group_ids="OPEN_A",
                pending_user_ids="",
            )
        )
    m = await start_x(feed, plugin, ["OPEN_A"])
    m.config.message_templates.push = template
    m.config.x_at_all["alice"] = True
    m.client.get_tweet_by_id = AsyncMock(return_value=t)
    (row,) = (await _api(feed.env, "queue"))["items"]
    peer = qq[1][0].adapter
    send = peer.request
    sends = []

    async def disconnect(req):
        if req.url.path.endswith("/files"):
            return Response(200, content=b'{"file_info":"image","ttl":60}')
        result = await send(req)
        if req.url.path.endswith("/messages"):
            sends.append(
                req.json.get("content") or req.json.get("media", {}).get("file_info")
            )
            if len(sends) == 1:
                await feed.channels.record_channel_disconnected(
                    "official_qq", still_connected=False
                )
        return result

    monkeypatch.setattr(peer, "request", disconnect)
    await release(feed, row, at_all=True)
    assert len(qq[3]) == 1 and "提醒" in sends[0], sends
    await feed.channels.record_channel_connected("official_qq")
    m = await start_x(feed, plugin, ["OPEN_A", "OPEN_B"])
    m.config.message_templates.push = "替换模板"
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["targets"][0]["part_progress"] == 1, row
    await release(feed, row, at_all=False)
    after = (await _api(feed.env, "queue"))["items"]
    assert len(sends) == 3 and sorted(sends[1:]) == sorted(["image", t.text]), (
        sends,
        [
            (
                r["status_reason"],
                r["targets"][0]["part_progress"],
                r["targets"][0]["total_parts"],
            )
            for r in after
        ],
    )


@pytest.mark.parametrize("concurrent_write", [False, True])
async def test_first_profile_write_checks_database_before_caching(
    feed, plugin, monkeypatch, concurrent_write
):
    pk, m = await setup_monitor(feed, plugin, monkeypatch, None)

    async def lookup(key):
        if concurrent_write:
            # Commit before the reload callback can replace the monitor config.
            async with feed.d.session() as db, db.begin():
                (await db.get(XTarget, pk)).user_id = "77"
        return XUser("42", key, "New name")

    m.client.get_user_by_username = AsyncMock(side_effect=lookup)
    resolved = await m._resolve_user("alice")
    expected = "77" if concurrent_write else "42"
    if concurrent_write:
        assert resolved is None and not m._user_ids.get("alice")
        resolved = await m._resolve_user("alice")
    async with feed.d.session() as db:
        saved = await db.get(XTarget, pk)
        assert saved.user_id == expected and saved.name == "Alice"
    assert resolved.id == m.config.x_user_ids["alice"] == expected
    m.client.get_user_by_username.assert_awaited_once()


async def test_history_download_does_not_hold_the_auto_turn(feed, plugin, monkeypatch):
    m = await start_x(feed, plugin)
    started, resume, submitted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def archive(session, post, directory):
        started.set()
        await resume.wait()
        clip = directory / "held.mp4"
        clip.write_bytes(b"archive")
        post.media_items[0].file_path = clip

    async def send(**params):
        submitted.set()
        return await original(**params)

    original = feed.bot.send_group_msg
    monkeypatch.setattr(feed.bot, "send_group_msg", send)
    monkeypatch.setattr(
        plugin("x_monitor", "push_handler"), "materialize_tweet_media", archive
    )
    old = tweet(101)
    old.media_items = [TweetMediaItem("video", "https://media.invalid/v.mp4")]
    m.client.fetch_user_tweets.return_value = [tweet(102, 0), old]
    try:
        assert await m._check_user_tweets("alice")
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(submitted.wait(), 5)
    finally:
        resume.set()
        await m._drain_pending_deliveries()
    (row,) = (await _api(feed.env, "queue"))["items"]
    assert row["event_id"] == "101" and row["media_status"] == "available"
    assert len(feed.posts) == 1 and "首份推文102" in feed.posts[0][2]


@pytest.mark.parametrize("manual", [False, True])
async def test_backlog_reserves_download_capacity_for_delivery(
    feed, plugin, monkeypatch, manual
):
    m = await start_x(feed, plugin)
    busy, resume, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = []

    async def download(session, post, directory):
        started.append(post.id)
        if len(started) <= 2:
            if len(started) == 2:
                busy.set()
            await resume.wait()
        path = directory / "image.jpg"
        path.write_bytes(b"image")
        post.media_items[0].file_path = path

    original = feed.bot.send_group_msg

    async def send(**params):
        receipt = await original(**params)
        if "首份推文105" in str(params["message"]):
            sent.set()
        return receipt

    monkeypatch.setattr(feed.bot, "send_group_msg", send)
    monkeypatch.setattr(
        plugin("x_monitor", "push_handler"), "materialize_tweet_media", download
    )
    posts = [tweet(i) for i in range(101, 104)]
    if not manual:
        posts.append(tweet(104, 0))
    for post in posts:
        post.media_items = [
            TweetMediaItem("image", f"https://media.invalid/{post.id}.jpg")
        ]
    if not manual:
        posts.append(tweet(105, 0))
    m.client.fetch_user_tweets.return_value = posts[::-1]
    try:
        assert await m._check_user_tweets("alice")
        await asyncio.wait_for(busy.wait(), 5)
        if manual:
            rows = (await _api(feed.env, "queue"))["items"]
            (queued,) = [row for row in rows if row["event_id"] not in started]
            first = queued["event_id"]
            await asyncio.wait_for(release(feed, queued), 5)
        else:
            first = "104"
            await asyncio.wait_for(sent.wait(), 5)
        assert len(started) == 3 and started[-1] == first
        assert f"首份推文{first}" in feed.posts[0][2] and "CQ:image" in feed.posts[0][2]
        if not manual:
            assert "首份推文105" in feed.posts[1][2]
    finally:
        resume.set()
        await asyncio.wait_for(m._drain_pending_deliveries(), 6)
    assert len(feed.posts) == (1 if manual else 2)
    assert sorted(started) == sorted(post.id for post in posts if post.media_items)
    rows = (await _api(feed.env, "queue"))["items"]
    assert {row["event_id"] for row in rows} == {"101", "102", "103"} - {first}
    assert all(row["media_status"] == "available" for row in rows)


@pytest.mark.parametrize("author", ["", "77", "42"])
async def test_legacy_lookup_requires_matching_numeric_author(feed, plugin, author):
    async with feed.d.session() as db, db.begin():
        db.add(
            XMonitorState(
                username="alice",
                initialized=True,
                last_tweet_id="100",
                pending_tweet_id="101",
                pending_group_ids="10001",
                pending_user_ids="",
            )
        )
    m = await start_x(feed, plugin)
    old = tweet(101)
    old.author_id = author
    m.client.get_tweet_by_id = AsyncMock(return_value=old)
    (entry,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, entry)
    assert len(feed.posts) == int(author == "42")
    if author == "42":
        import json

        row = await feed.d.store.get_item(entry["id"])
        assert json.loads(row.payload_json)["user_id"] == "42"
