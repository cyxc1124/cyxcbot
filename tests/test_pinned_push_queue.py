"""Pin lifetimes across the real poller, admin API, worker and local protocol peers."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed
from sqlalchemy import event, select
from test_dynamic_push_queue import _dated_feed, poll, post, release
from test_dynamic_push_queue import api_env as api_env
from test_dynamic_push_queue import feed as feed
from test_dynamic_push_queue import plugin as plugin
from test_dynamic_push_queue import qq as qq
from test_push_admin_contract import _api, _selection
from test_push_policy import TIMEOUT, _patch

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, DynamicTimelineCapture, PushAttempt
from shared.push.permit import SubmissionPermit
from shared.push.types import CHANNEL_OFFICIAL_QQ, CHANNEL_ONEBOT


def page(pin, *, last=1000, old=86400):
    items = [post(last, age=old)]
    if pin:
        top = post(pin, age=old)
        top.is_pinned = True
        items.insert(0, top)
    return items, pin


async def start(feed, **options):
    m = await feed.start(baseline=False, **options)
    await poll(m, *page(100))
    assert not feed.posts
    return m


async def pins(feed):
    rows = await _api(feed.env, "queue?event_type=pinned")
    return rows["items"]


async def reconnect(feed, channel=CHANNEL_ONEBOT):
    await feed.channels.record_channel_disconnected(channel, still_connected=False)
    await feed.channels.record_channel_connected(channel)


async def test_online_old_post_pin_ignores_dynamic_age(feed):
    await _patch(feed.env, {TIMEOUT: 1})
    m = await start(feed)
    await poll(m, *page(200))
    assert len(feed.posts) == 1 and "置顶" in feed.posts[0][2]
    assert not await pins(feed)
    (data,) = (await _api(feed.env, "queue?status=all"))["items"]
    assert data["event_type"] == "pinned" and data["event_time"] < data["observed_at"]
    await poll(m, *page(200))
    assert len(feed.posts) == 1


@pytest.mark.parametrize("restart", [False, True])
async def test_recovery_keeps_only_latest_pin_without_replaying(feed, restart):
    m = await start(feed)
    if restart:
        m = await feed.start()
    else:
        await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    assert old["enqueue_reason"] == "pinned_change_backlog"
    await reconnect(feed)
    await poll(m, *page(300))
    (current,) = await pins(feed)
    assert current["event_id"] == "300" and current["id"] != old["id"]
    assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"
    assert not (await release(feed, old))["accepted_ids"]
    await poll(m, *page(300))
    assert not feed.posts
    await release(feed, current)
    assert len(feed.posts) == 1 and "300" in feed.posts[0][2]


@pytest.mark.parametrize("change", ["unavailable", "cancel", "replace", "same"])
async def test_check_at_release(feed, change):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    m.fetcher.fetch_user_dynamics.return_value = {
        "cancel": page(None),
        "replace": page(300),
        "same": page(200),
        "unavailable": None,
    }[change]
    await release(feed, old)
    row = await _api(feed.env, f"queue/{old['id']}")
    assert row["status"] == {"same": "completed", "unavailable": "pending"}.get(
        change, "expired"
    )
    assert len(feed.posts) == int(change == "same")
    if change == "unavailable":
        assert "核实" in row["status_reason"]
    if change == "replace":
        assert [r["event_id"] for r in await pins(feed)] == ["300"]


async def test_revert_without_body_delivery_is_silent(feed):
    m = await start(feed)
    for value in (200, 300, 100):
        await reconnect(feed)
        await poll(m, *page(value))
    assert not feed.posts and not await pins(feed)
    assert all(
        r["status"] == "expired"
        for r in (await _api(feed.env, "queue?status=all"))["items"]
    )


async def test_repin_is_new_round_and_old_approval_stays_closed(feed):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (first,) = await pins(feed)
    await _api(feed.env, "queue/ignore", {"items": [_selection(first)]})
    await poll(m, *page(200))
    assert not await pins(feed)
    for value in (300, 200):
        await reconnect(feed)
        await poll(m, *page(value))
    (current,) = await pins(feed)
    assert current["event_id"] == "200" and current["id"] != first["id"]
    assert not (await release(feed, first))["accepted_ids"]
    await release(feed, current)
    assert len(feed.posts) == 1


async def test_publication_and_pin_advance_separately(feed):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(1001))
    rows = (await _api(feed.env, "queue"))["items"]
    assert {r["event_type"] for r in rows} == {"dynamic", "pinned"}
    (pin,) = await pins(feed)
    await _api(feed.env, "queue/ignore", {"items": [_selection(pin)]})
    (ordinary,) = (await _api(feed.env, "queue"))["items"]
    assert ordinary["event_id"] == pin["event_id"]
    await release(feed, ordinary)
    assert len(feed.posts) == 1 and "置顶" not in feed.posts[0][2]


async def test_revert_after_mixed_channel_success_only_notifies_reached_target(
    feed, qq
):
    _, _, _, official, _ = qq
    m = await start(feed, groups=["10001", "OPEN_A"])
    await reconnect(feed, CHANNEL_OFFICIAL_QQ)
    await poll(m, *page(200))
    assert len(feed.posts) == 1 and not official
    (mixed,) = await pins(feed)
    assert mixed["target_counts"]["sent"] == 1
    await reconnect(feed)
    await poll(m, *page(100))
    (reverted,) = await pins(feed)
    assert [t["target_id"] for t in reverted["targets"]] == ["10001"]
    await release(feed, reverted)
    assert len(feed.posts) == 2 and not official


async def test_legacy_change_retains_original_pin_on_return(feed):
    data = dict(
        dynamic_id=200,
        is_pinned=True,
        at_all=False,
        message=[{"type": "text", "data": {"text": "置顶内容"}}],
        groups=["10001"],
        users=[],
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100",
                last_dynamic_id=1000,
                pinned_dynamic_id=100,
                initialized=True,
                pending_deliveries=json.dumps([data]),
            )
        )
    m = await feed.start()
    (old,) = await pins(feed)
    assert not feed.posts
    await poll(m, *page(100))
    assert not feed.posts and not await pins(feed)
    assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"


async def test_late_validation_cannot_clobber_a_newer_page(feed):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (row,) = await pins(feed)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def race(*a, after_id=None, **kw):
        if after_id is None:
            entered.set()
            await resume.wait()
            return page(200)
        return page(300)

    m.fetcher.fetch_user_dynamics = race
    result = await _api(feed.env, "queue/release", {"items": [_selection(row)]})
    try:
        await asyncio.wait_for(entered.wait(), 4)
        await reconnect(feed)
        assert await asyncio.wait_for(m._check_user_dynamic("100"), 4)
    finally:
        resume.set()
        await asyncio.wait_for(feed.d.wait_for_batch(result["batch"]["id"]), 4)
    assert not feed.posts
    (latest,) = await pins(feed)
    assert latest["event_id"] == "300"
    assert (await _api(feed.env, f"queue/{row['id']}"))["status"] == "expired"


async def test_replacement_while_rendering_is_not_delivered(feed):
    m = await start(feed, screenshots=True)
    await reconnect(feed)
    await poll(m, *page(200))
    (row,) = await pins(feed)

    async def render(dynamic):
        m.fetcher.fetch_user_dynamics.return_value = page(300)
        return b"image"

    m._fetch_dynamic_screenshot = render
    await release(feed, row)
    (latest,) = await pins(feed)
    assert latest["event_id"] == "300" and not feed.posts


async def test_change_on_first_page_survives_incomplete_scan_and_restart(feed):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (first,) = await pins(feed)
    await reconnect(feed)

    async def interrupt(*args, on_page, **kwargs):
        await on_page(page(300)[0])
        return None

    m.fetcher.fetch_user_dynamics = interrupt
    assert not await m._check_user_dynamic("100")
    assert not feed.posts
    assert (await _api(feed.env, f"queue/{first['id']}"))["status"] == "expired"
    restored = await feed.start()
    await poll(restored, *page(200))
    (current,) = await pins(feed)
    assert current["id"] != first["id"] and current["event_id"] == "200"
    assert not feed.posts


async def test_expired_approval_does_not_pass_a_repin_after_cleanup(feed):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    await _api(feed.env, "queue/ignore", {"items": [_selection(old)]})
    await feed.d.store.cleanup_terminal_items(
        retention_days=1, now=utcnow() + timedelta(days=2)
    )
    await reconnect(feed)
    await poll(m, *page(300))
    await reconnect(feed)
    await poll(m, *page(200))
    (new,) = await pins(feed)
    assert new["id"] != old["id"]
    assert not (await release(feed, old))["accepted_ids"]
    assert not feed.posts


async def test_ignored_unknown_pin_body_can_require_a_revert(feed):
    m = await start(feed)

    async def unknown(**kw):
        raise TimeoutError

    feed.bot.send_group_msg = unknown
    await poll(m, *page(200))
    (prior,) = await pins(feed)
    assert prior["target_counts"]["uncertain"] == 1
    await _api(feed.env, "queue/ignore", {"items": [_selection(prior)]})
    await reconnect(feed)
    await poll(m, *page(100))
    (new,) = await pins(feed)
    assert new["event_id"] == "100"


async def test_first_online_observation_is_per_channel_and_restart_safe(feed, qq):
    _, _, _, official, _ = qq
    m = await start(feed, groups=["10001", "OPEN_A"])
    await reconnect(feed, CHANNEL_ONEBOT)
    await poll(m, *page(200))
    assert len(official) == 1 and not feed.posts
    (old,) = await pins(feed)
    restarted = await feed.start(groups=["10001", "OPEN_A"])
    await poll(restarted, *page(200))
    assert (await pins(feed))[0]["id"] == old["id"]
    await release(feed, old)
    assert len(official) == len(feed.posts) == 1


async def test_pin_change_rolls_back_together_with_approval(feed, monkeypatch):
    m = await start(feed)
    original = feed.d.stage_event

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("no commit")

    with monkeypatch.context() as patch:
        patch.setattr(feed.d, "stage_event", fail)
        m.fetcher.fetch_user_dynamics.return_value = page(200)
        assert not await m._check_user_dynamic("100")
    assert (
        not feed.posts and not await pins(feed) and m.pinned_dynamic_ids["100"] == 100
    )
    await poll(m, *page(200))
    assert not feed.posts and len(await pins(feed)) == 1


async def test_filter_and_manual_batch_order_use_pin_observation_time(feed):
    from urllib.parse import urlencode

    m = await start(feed)
    await reconnect(feed)
    items, current = page(200)
    items.append(post(1001, age=600))
    await poll(m, items, current)
    query = urlencode({"start_time": (utcnow() - timedelta(minutes=1)).isoformat()})
    (row,) = (await _api(feed.env, "queue?" + query))["items"]
    assert row["event_type"] == "pinned" and row["event_time"] < row["observed_at"]
    regular, pin = (await _api(feed.env, "queue"))["items"]
    assert pin["id"] == row["id"]
    result = await release(feed, pin, regular)
    assert result["accepted_ids"] == [regular["id"], pin["id"]]
    assert "1001" in feed.posts[0][2] and "200" in feed.posts[1][2]


async def test_pin_failure_does_not_hide_ordinary_post(feed, monkeypatch):
    m = await start(feed)
    original = feed.d.stage_event

    async def fail_pin(request, **kw):
        if request.event_type == "pinned":
            raise RuntimeError("fail this observation")
        return await original(request, **kw)

    monkeypatch.setattr(feed.d, "stage_event", fail_pin)
    items, pin = page(200)
    items.append(post(1001))
    m.fetcher.fetch_user_dynamics.return_value = items, pin
    assert not await m._check_user_dynamic("100")
    await m._drain_pending_deliveries()
    assert m.pinned_dynamic_ids["100"] == 100 and m.last_dynamic_ids["100"] == 1001
    assert len(feed.posts) == 1 and "1001" in feed.posts[0][2]


async def test_rejoin_does_not_inherit_original_pin_eligibility(feed):
    from shared.push.subscriptions import update_subscriptions

    m = await start(feed, groups=["10001", "10002"])
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    for names in (["10002"], ["10001", "10002", "10003"]):
        async with feed.d.session() as db, db.begin():
            await update_subscriptions(
                db,
                "dynamic_monitor",
                "100",
                {("group", name) for name in names},
                previous={("group", "10001"), ("group", "10002")},
            )
    m.config.dynamic_monitor_mapping["100"].append("10003")
    await release(feed, old)
    assert [p[1] for p in feed.posts] == ["10002"]


async def test_changed_pin_after_qq_prefix_cannot_send_old_body(feed, qq, monkeypatch):
    _, bots, _, posts, _ = qq
    m = await start(feed, groups=["OPENID_B"])
    m.config.dynamic_at_all["100"] = True
    peer = bots[0].adapter
    send = peer.request

    async def change(request):
        reply = await send(request)
        if request.url.path.endswith("/messages"):
            m.fetcher.fetch_user_dynamics.return_value = page(300)
        return reply

    monkeypatch.setattr(peer, "request", change)
    await poll(m, *page(200))
    assert len(posts) == 1
    (new,) = await pins(feed)
    assert new["event_id"] == "300"
    (old,) = (await _api(feed.env, "queue?status=expired"))["items"]
    assert old["event_id"] == "200"
    detail = await _api(feed.env, f"queue/{old['id']}")
    assert [
        a["part_key"] for a in detail["delivery_attempts"] if a["status"] == "confirmed"
    ] == ["prefix"]
    await reconnect(feed, CHANNEL_OFFICIAL_QQ)
    await poll(m, *page(100))
    assert not await pins(feed) and len(posts) == 1


async def test_real_resource_lifetime_uses_only_platform_sender(feed, monkeypatch):
    module = feed.module
    m = module.DynamicMonitor(
        module.Config(
            dynamic_monitor_mapping={"100": ["10001"]}, enable_screenshot=False
        ),
        dispatcher=feed.d,
    )
    monkeypatch.setattr(module, "register_poll_job", lambda **kw: None)
    monkeypatch.setattr(module, "remove_poll_job", lambda: None)
    await m.start_monitoring()
    try:
        assert feed.d.get_handler("dynamic_monitor") is m._handler
        m.sender.send_message = AsyncMock(side_effect=AssertionError("direct sender"))
        m.fetcher.fetch_user_dynamics = AsyncMock()
        await poll(m, *page(100))
        await reconnect(feed)
        items, pin = page(200)
        items.append(post(1001, age=60))
        await poll(m, items, pin)
        assert (await _api(feed.env, "summary"))["pending_count"] == 2
        assert not m.sender.send_message.await_count and not feed.posts
    finally:
        await m.stop_monitoring()
    assert m.session.closed and not m._poll_tasks
    assert feed.d.get_handler("dynamic_monitor") is None
    assert not await m._check_user_dynamic("100")


@pytest.mark.parametrize("cancel", [False, True])
async def test_pin_commit_without_ack_recovers_without_restart(
    feed, monkeypatch, cancel
):
    m = await start(feed)
    await reconnect(feed)
    stage = feed.d.stage_event

    async def lose_reply(request, **kw):
        plan = await stage(request, **kw)
        task = asyncio.current_task()

        def lost(_):
            if cancel:
                task.cancel()
            else:
                raise ConnectionError("commit reply lost")

        event.listen(kw["session"].sync_session, "after_commit", lost, once=True)
        return plan

    with monkeypatch.context() as patch:
        patch.setattr(feed.d, "stage_event", lose_reply)
        m.fetcher.fetch_user_dynamics.return_value = page(200)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await m._check_user_dynamic("100")
        else:
            assert not await m._check_user_dynamic("100")
    (old,) = await pins(feed)
    assert old["event_id"] == "200"
    async with feed.d.session() as db:
        assert (await db.get(DynamicMonitorState, "100")).pinned_queue_item_id == old[
            "id"
        ]
    items, pin = page(300)
    items.append(post(1001))
    for _ in range(2):
        await poll(m, items, pin)
    assert len(feed.posts) == 1 and "1001" in feed.posts[0][2]
    (current,) = await pins(feed)
    assert current["event_id"] == "300"
    assert not (await release(feed, old))["accepted_ids"]
    async with feed.d.session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert (
            state.last_dynamic_id,
            state.pinned_dynamic_id,
            state.pinned_queue_item_id,
        ) == (1001, 300, current["id"])
        assert not (await db.scalars(select(DynamicTimelineCapture))).all()


@pytest.mark.parametrize("group", ["10001", "OPENID_B"])
@pytest.mark.parametrize("change", [100, 300])
async def test_reserved_body_cannot_change_recipient_baseline(feed, qq, group, change):
    m = await start(feed, groups=[group])
    await reconnect(feed, CHANNEL_ONEBOT if group.isdigit() else CHANNEL_OFFICIAL_QQ)
    await poll(m, *page(200))
    (old,) = await pins(feed)

    async def lookup(*args, **kwargs):
        async with feed.d.session() as db:
            reserved = await db.scalar(
                select(PushAttempt.id).filter_by(status="reserved", part_key="body:0")
            )
        return page(change if reserved else 200)

    m.fetcher.fetch_user_dynamics.side_effect = lookup
    await release(feed, old)
    m.fetcher.fetch_user_dynamics.side_effect = None
    expired = await _api(feed.env, f"queue/{old['id']}")
    assert [(a["part_key"], a["status"]) for a in expired["delivery_attempts"]] == [
        ("body:0", "not_sent")
    ]
    assert [r["event_id"] for r in await pins(feed)] == (
        ["300"] if change == 300 else []
    )
    assert not qq[3] and not feed.posts
    await poll(m, *page(200))
    assert len(qq[3]) + len(feed.posts) == 1 and not await pins(feed)


async def test_poll_fences_pin_before_first_write_without_stopping_post(
    feed, monkeypatch
):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    validate = m._handler.validate_before_release
    transaction = m._timeline.transaction
    valid = SubmissionPermit.valid
    checked, resume, writing, finish, retried = (asyncio.Event() for _ in range(5))
    approvals = []

    async def after_check(*args, **kw):
        result = await validate(*args, **kw)
        async with feed.d.session() as db:
            reserved = await db.scalar(
                select(PushAttempt.id).filter_by(status="reserved")
            )
        if reserved and result.status == "valid":
            checked.set()
            await resume.wait()
        return result

    async def wait_for_writer(*args, **kw):
        writing.set()
        await finish.wait()
        return await transaction(*args, **kw)

    def observe_permit(permit, attempt_id):
        allowed = valid(permit, attempt_id)
        if resume.is_set() and not finish.is_set():
            approvals.append(allowed)
            retried.set()
        return allowed

    monkeypatch.setattr(m._handler, "validate_before_release", after_check)
    monkeypatch.setattr(SubmissionPermit, "valid", observe_permit)
    batch = await _api(feed.env, "queue/release", {"items": [_selection(old)]})
    try:
        await asyncio.wait_for(checked.wait(), 4)
        monkeypatch.setattr(m._timeline, "transaction", wait_for_writer)
        m.fetcher.fetch_user_dynamics.return_value = [post(1001)], None
        checking = asyncio.create_task(m._check_user_dynamic("100"))
        await asyncio.wait_for(writing.wait(), 4)
        resume.set()
        await asyncio.wait_for(retried.wait(), 4)
    finally:
        resume.set()
        finish.set()
    assert await checking
    await asyncio.wait_for(feed.d.wait_for_batch(batch["batch"]["id"]), 4)
    await m._drain_pending_deliveries()
    assert approvals and not any(approvals)
    assert len(feed.posts) == 1 and "1001" in feed.posts[0][2]
    detail = await _api(feed.env, f"queue/{old['id']}")
    assert detail["status"] == "expired"
    assert [a["status"] for a in detail["delivery_attempts"]] == ["not_sent"]


async def test_unpin_during_transport_keeps_confirmed_receipt(feed, monkeypatch):
    m = await start(feed)
    entered, resume = asyncio.Event(), asyncio.Event()
    send = feed.bot.send_group_msg

    async def delayed(**kwargs):
        entered.set()
        await resume.wait()
        return await send(**kwargs)

    monkeypatch.setattr(feed.bot, "send_group_msg", delayed)
    m.fetcher.fetch_user_dynamics.return_value = page(200)
    assert await m._check_user_dynamic("100")
    try:
        await asyncio.wait_for(entered.wait(), 4)
        m.fetcher.fetch_user_dynamics.return_value = page(None)
        assert await asyncio.wait_for(m._check_user_dynamic("100"), 4)
    finally:
        resume.set()
    await m._drain_pending_deliveries()
    (row,) = (await _api(feed.env, "queue?status=expired"))["items"]
    detail = await _api(feed.env, f"queue/{row['id']}")
    assert [a["status"] for a in detail["delivery_attempts"]] == ["confirmed"]
    assert len(feed.posts) == 1


@pytest.mark.parametrize("outcome", ["rejected", "confirmed", "unknown"])
async def test_first_poll_after_restart_cannot_promote_an_unsettled_body(
    feed, monkeypatch, outcome
):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    m = await feed.start()
    m.fetcher.fetch_user_dynamics.return_value = page(200)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        entered.set()
        await resume.wait()
        if outcome == "rejected":
            raise ActionFailed(status="failed", retcode=100, message="拒绝")
        if outcome == "unknown":
            raise TimeoutError
        return {"message_id": 1}

    with monkeypatch.context() as patch:
        patch.setattr(feed.bot, "send_group_msg", delayed)
        batch = await _api(feed.env, "queue/release", {"items": [_selection(old)]})
        try:
            await asyncio.wait_for(entered.wait(), 4)
            assert await m._check_user_dynamic("100")
            async with feed.d.session() as db:
                state = await db.get(DynamicMonitorState, "100")
                assert state.pin_origins["group:10001"][1] == 100
        finally:
            resume.set()
            await asyncio.wait_for(feed.d.wait_for_batch(batch["batch"]["id"]), 5)
    detail = await _api(feed.env, f"queue/{old['id']}")
    assert [a["status"] for a in detail["delivery_attempts"]] == [outcome]
    await poll(m, *page(100))
    assert len(feed.posts) == int(outcome != "rejected")
    assert not await pins(feed)


@pytest.mark.parametrize("change", [None, 300])
@pytest.mark.parametrize("group", ["10001", "OPEN_A"])
async def test_old_pin_closed_before_ordinary_capture_even_if_same_id_returns(
    feed, qq, monkeypatch, group, change
):
    m = await start(feed, groups=[group])
    channel = CHANNEL_ONEBOT if group.isdigit() else CHANNEL_OFFICIAL_QQ
    await reconnect(feed, channel)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    entered, resume = asyncio.Event(), asyncio.Event()
    capture = m._timeline._capture_page

    async def hold(*args, **kwargs):
        entered.set()
        await resume.wait()
        await capture(*args, **kwargs)

    monkeypatch.setattr(m._timeline, "_capture_page", hold)
    await reconnect(feed, channel)
    items, pin = page(change)
    items.append(post(1001))
    m.fetcher.fetch_user_dynamics.return_value = items, pin
    checking = asyncio.create_task(m._check_user_dynamic("100"))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        m.fetcher.fetch_user_dynamics.return_value = page(200)
        result = await _api(feed.env, "queue/release", {"items": [_selection(old)]})
        assert not result["accepted_ids"] and result["batch"] is None
        assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"
    finally:
        resume.set()
        assert await asyncio.wait_for(checking, 4)
    await m._drain_pending_deliveries()
    detail = await _api(feed.env, f"queue/{old['id']}")
    assert not detail["delivery_attempts"]
    assert len(feed.posts) + len(qq[3]) == 1
    await reconnect(feed, channel)
    await poll(m, *page(200))
    assert not (await release(feed, old))["accepted_ids"]
    if change is None:
        assert not await pins(feed)
    else:
        (current,) = await pins(feed)
        assert current["id"] != old["id"] and current["event_id"] == "200"
        await release(feed, current)
        assert len(feed.posts) + len(qq[3]) == 2


@pytest.mark.parametrize("replacement", [None, 300])
@pytest.mark.parametrize("reload_monitor", [True, False])
async def test_failed_rotation_cannot_restore_old_selection(
    feed, monkeypatch, replacement, reload_monitor
):
    m = await start(feed)
    await reconnect(feed)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    original = m._timeline.pins._write

    async def rollback(db, *args):
        await original(db, *args)
        await db.flush()
        raise RuntimeError("rollback after rotation")

    with monkeypatch.context() as patch:
        patch.setattr(m._timeline.pins, "_write", rollback)
        m.fetcher.fetch_user_dynamics.return_value = page(replacement)
        assert not await m._check_user_dynamic("100")
    if reload_monitor:
        m = await feed.start()
    await poll(m, *page(200))
    assert not (await release(feed, old))["accepted_ids"]
    detail = await _api(feed.env, f"queue/{old['id']}")
    assert detail["status"] == "expired" and not detail["delivery_attempts"]
    assert not feed.posts
    if replacement is None:
        assert not await pins(feed)
    else:
        (new,) = await pins(feed)
        assert new["id"] != old["id"] and new["event_id"] == "200"
        await release(feed, new)
        assert len(feed.posts) == 1


@pytest.mark.parametrize(
    "channel,group", [("onebot", "10001"), ("official_qq", "OPEN_A")]
)
async def test_in_progress_release_rechecks_observed_break_after_rollback(
    feed, qq, monkeypatch, channel, group
):
    m = await start(feed, groups=[group], screenshots=True)
    await reconnect(feed, channel)
    await poll(m, *page(200))
    (old,) = await pins(feed)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def render(item):
        entered.set()
        await resume.wait()
        return None

    m._fetch_dynamic_screenshot = render
    task = asyncio.create_task(release(feed, old))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        with monkeypatch.context() as patch:
            patch.setattr(
                feed.d.store,
                "expire_by_source",
                AsyncMock(side_effect=OSError("write failed")),
            )
            m.fetcher.fetch_user_dynamics.return_value = page(None)
            assert not await m._check_user_dynamic("100")
        m.fetcher.fetch_user_dynamics.return_value = page(200)
    finally:
        resume.set()
        await asyncio.wait_for(task, 5)
    assert not feed.posts and not qq[3]
    assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"


@pytest.mark.parametrize("video", [False, True])
async def test_pin_validation_narrows_post_even_before_next_poll(feed, video):
    m = await _dated_feed(feed)
    await poll(m, *page(40, last=100))
    await reconnect(feed)
    post_and_pin = post(103, video=video, reliable=False)
    post_and_pin.is_pinned = True
    await poll(m, [post_and_pin, post(100, age=600)], 103)
    queued = (await _api(feed.env, "queue"))["items"]
    pin = next(r for r in queued if r["event_type"] == "pinned")
    ordinary = next(r for r in queued if r["event_type"] != "pinned")
    m.fetcher.fetch_user_dynamics.return_value = page(103, last=100, old=120)
    await release(feed, pin)
    assert sorted(t[1] for t in feed.posts) == ["10001", "10002"]
    assert not (await release(feed, ordinary))["accepted_ids"]
    (corrected,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, corrected)
    assert [t[1] for t in feed.posts[2:]] == ["10001"]


@pytest.mark.parametrize("phase", ["before_insert", "while_paging", "after_read"])
@pytest.mark.parametrize("video", [False, True])
async def test_pin_time_rechecked_across_capture_handoff(
    feed, monkeypatch, phase, video
):
    m = await _dated_feed(feed)
    await poll(m, *page(40, last=100))
    await reconnect(feed)
    first = post(103, video=video)
    first.is_pinned = True
    first.title = first.body_text = "首次正文"
    entered, resume, observed = (asyncio.Event() for _ in range(3))
    name = {
        "before_insert": "_capture_page",
        "while_paging": "_stage",
        "after_read": "_admit",
    }[phase]
    original = getattr(m._timeline, name)

    async def block(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(m._timeline, name, block)
    m.fetcher.fetch_user_dynamics.return_value = [first, post(100, age=600)], 103
    polling = asyncio.create_task(m._check_user_dynamic("100"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        (pin,) = await pins(feed)
        item = await feed.d.store.get_item(pin["id"])

        async def read_pin(*args, **kwargs):
            observed.set()
            return page(103, last=100, old=120)

        m.fetcher.fetch_user_dynamics.side_effect = read_pin
        validating = asyncio.create_task(m._handler.validate_before_release(item))
        await asyncio.wait_for(observed.wait(), 5)
        if phase != "after_read":
            assert (await asyncio.wait_for(validating, 5)).status == "valid"
    finally:
        resume.set()
    assert await asyncio.wait_for(polling, 5)
    assert (await asyncio.wait_for(validating, 5)).status == "valid"
    await asyncio.wait_for(m._drain_pending_deliveries(), 5)
    assert not feed.posts
    (regular,) = [
        r
        for r in (await _api(feed.env, "queue"))["items"]
        if r["event_type"] != "pinned"
    ]
    assert regular["event_type"] == ("video" if video else "dynamic")
    assert "首次正文" in regular["summary"]
    await release(feed, regular)
    assert [p[1] for p in feed.posts] == ["10001"]
    assert not feed.d.publications.pending("100")


@pytest.mark.parametrize("pinned_first", [True, False])
async def test_pin_recheck_uses_earliest_time_before_page_deduplication(
    feed, pinned_first
):
    from utils.bilibili_api import DynamicFetcher

    m = await _dated_feed(feed)
    await poll(m, *page(40, last=100))
    await reconnect(feed)
    untrusted = post(103, reliable=False)
    untrusted.is_pinned = True
    await poll(m, [untrusted, post(100, age=600)], 103)
    (pin,) = await pins(feed)

    def entry(age, pinned):
        modules = {
            "module_author": {
                "mid": 100,
                "name": "作者",
                "pub_ts": int(utcnow().timestamp()) - age,
            },
            "module_dynamic": {"desc": {"text": "复核正文"}},
        }
        if pinned:
            modules["module_tag"] = {"text": "置顶"}
        return {"id_str": "103", "type": "DYNAMIC_TYPE_WORD", "modules": modules}

    m.fetcher = DynamicFetcher(object())
    m.fetcher._fetch_user_dynamic_page = AsyncMock(
        return_value={
            "items": [entry(1, pinned_first), entry(120, not pinned_first)],
            "has_more": False,
        }
    )
    await release(feed, pin)
    assert sorted(p[1] for p in feed.posts) == ["10001", "10002"]
    (ordinary,) = (await _api(feed.env, "queue"))["items"]
    await release(feed, ordinary)
    assert [p[1] for p in feed.posts[2:]] == ["10001"]


@pytest.mark.parametrize("video", [False, True])
async def test_cancel_during_pin_rotation_retains_same_page_original(
    feed, qq, monkeypatch, video
):
    m = await start(feed, groups=["10001", "OPEN_A"])
    first = post(1001, reliable=False, video=video)
    first.title = first.body_text = "首份正文"
    items, pin = page(200)
    m.fetcher.fetch_user_dynamics.return_value = [*items, first], pin
    writing = asyncio.Event()
    rotate = m._timeline.pins._write

    async def pause(*args, **kwargs):
        await rotate(*args, **kwargs)
        writing.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(m._timeline.pins, "_write", pause)
        checking = asyncio.create_task(m._check_user_dynamic("100"))
        try:
            await asyncio.wait_for(writing.wait(), 4)
            first.title = first.body_text = "新正文"
            first.timestamp_from_api = True
        finally:
            checking.cancel()
            with pytest.raises(asyncio.CancelledError):
                await checking

    assert not feed.posts and not qq[3]
    assert m.last_dynamic_ids["100"] == 1000
    await poll(m, [*items, post(1001, video=video)], pin)
    assert not feed.posts and not qq[3]
    rows = (await _api(feed.env, "queue"))["items"]
    (ordinary,) = [row for row in rows if row["event_type"] != "pinned"]
    assert ordinary["summary"] == "首份正文"
    assert ordinary["event_type"] == ("video" if video else "dynamic")
    assert not feed.d.publications.uncommitted_pages
    await release(feed, ordinary)
    assert len(feed.posts) == len(qq[3]) == 1
    assert "首份正文" in feed.posts[0][2]
    assert [row["event_id"] for row in await pins(feed)] == ["200"]


@pytest.mark.parametrize("pin_first", [False, True])
async def test_older_undated_video_keeps_original_members_after_restart(
    feed, pin_first
):
    from shared.push.subscriptions import update_subscriptions

    groups = ["10001", "10002"]
    m = await start(feed, groups=groups)
    await reconnect(feed)
    old = post(1001, video=True, reliable=False)
    old.is_pinned = pin_first
    if pin_first:
        await poll(m, *page(200))
        (prior,) = await pins(feed)
        m.fetcher.fetch_user_dynamics.return_value = [old, post(1000, age=600)], 1001
        await release(feed, prior)
    else:

        async def partial(*args, on_page, **kwargs):
            await on_page([post(1002, age=600)])
            return None

        m.fetcher.fetch_user_dynamics.side_effect = partial
        assert not await m._check_user_dynamic("100")
    assert not feed.posts and m.last_dynamic_ids["100"] == 1000
    async with feed.d.session() as db, db.begin():
        before = {("group", g) for g in groups}
        for new_groups in (["10002"], [*groups, "10003"]):
            members = {("group", g) for g in new_groups}
            await update_subscriptions(
                db, "dynamic_monitor", "100", members, previous=before
            )
            before = members
    m = await feed.start(groups=new_groups)
    await poll(m, [post(1003), old, post(1000, age=600)], 1001 if pin_first else None)
    assert sorted(p[1] for p in feed.posts if "1003" in p[2]) == new_groups
    (item,) = (await _api(feed.env, "queue?event_type=video"))["items"]
    await release(feed, item)
    assert [p[1] for p in feed.posts if "内容 1001" in p[2]] == ["10002"]


@pytest.mark.parametrize("initial_time_known", [False, True])
async def test_publication_correction_updates_filter_and_manual_order(
    feed, initial_time_known
):
    from urllib.parse import urlencode

    from shared.db.defaults import utcnow

    m = await start(feed)
    await reconnect(feed)
    video_id, ordinary_id = (1001, 1002) if initial_time_known else (1002, 1001)
    first = post(video_id, video=True, reliable=initial_time_known, age=300)
    first.is_pinned = True
    normal = post(ordinary_id, age=600)
    baseline = post(1000, age=5000)
    await poll(m, [first, normal, baseline], video_id)
    (pin,) = await pins(feed)
    corrected = post(video_id, video=True, age=1200 if initial_time_known else 450)
    m.fetcher.fetch_user_dynamics.return_value = [corrected, normal, baseline], None
    await release(feed, pin)
    assert not feed.posts
    await feed.start()
    rows = (await _api(feed.env, "queue"))["items"]
    assert [r["event_id"] for r in rows] == ["1001", "1002"]
    cutoff = utcnow() - timedelta(seconds=900 if initial_time_known else 400)
    selected = await _api(
        feed.env, "queue?" + urlencode({"end_time": cutoff.isoformat()})
    )
    assert selected["total"] == (1 if initial_time_known else 2)
    result = await release(feed, *reversed(rows))
    assert result["accepted_ids"] == [r["id"] for r in rows]
    assert (
        len(feed.posts) == 2
        and "内容 1001" in feed.posts[0][2]
        and "内容 1002" in feed.posts[1][2]
    )
