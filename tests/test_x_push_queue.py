"""X timeline -> dispatcher -> admin -> local OneBot / official QQ peers."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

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

from shared.db.defaults import utcnow
from shared.db.models import XMonitorState, XTimelineCapture
from utils.x_api import XApiClient
from utils.x_api.models import TweetItem


def tweet(tid, age=600, text=None):
    return TweetItem(
        str(tid),
        text or f"首份推文{tid}",
        (utcnow() - timedelta(seconds=age)).isoformat(),
        "alice",
        "作者",
        f"https://x.com/alice/status/{tid}",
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
    m.client = XApiClient(object(), "test")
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
    from utils.x_api.models import TweetMediaItem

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
