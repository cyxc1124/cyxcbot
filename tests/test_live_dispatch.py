"""直播旧通知、双协议、并发及退订在统一执行器中的回归测试。"""

import asyncio
import json
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_live_push_queue import (
    CHANNEL_ONEBOT,
    Config,
    LiveMonitorState,
    LiveStatus,
    _make_live_monitor,
    _room,
    _user,
    _utc,
    lm_mod,
    lm_sender_mod,
)
from test_live_push_queue import (
    live_env as live_env,
)

from shared.adapter import outbound
from shared.adapter.qq_errors import LoggedQQApiError
from shared.notify.at_all import LIVE_AT_ALL_FALLBACK
from shared.notify.delivery import PendingDelivery
from shared.push import CHANNEL_OFFICIAL_QQ

START = int(_utc(17).timestamp())
LIVE = _room(status=LiveStatus.LIVE, start_ts=START)
ENDED = _room(status=LiveStatus.PREPARING)


def monitor_for(env, status="start", *, groups=("1001",), users=(), at_all=False):
    now, service, store, limiter, dispatcher, _ = env
    m = _make_live_monitor(
        now_box=now,
        channel_svc=service,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        groups=list(groups),
        users=list(users),
        at_all=at_all,
    )
    m.initialized_rooms["777"] = True
    if status == "end":
        state = m.room_states["777"]
        state.begin_session(START)
        state.sync_observed_status(LIVE, LiveStatus.LIVE)
        for gid in groups:
            state.record_start_delivered("group", gid)
        for uid in users:
            state.record_start_delivered("user", uid)
    return m


@pytest.fixture
async def bots(live_env, monkeypatch, tmp_path):
    _, service, *_ = live_env
    await service.record_channel_connected(CHANNEL_ONEBOT, at=_utc(16))
    await service.record_channel_connected(CHANNEL_OFFICIAL_QQ, at=_utc(16))
    bot = SimpleNamespace(
        send_group_msg=AsyncMock(),
        send_private_msg=AsyncMock(),
        send_to_group=AsyncMock(),
        send_to_c2c=AsyncMock(),
        fetch=AsyncMock(return_value=(LIVE, _user())),
    )
    monkeypatch.setattr(lm_mod.api_manager, "get_room_and_user_info", bot.fetch)
    monkeypatch.setattr(lm_mod.api_manager, "init", AsyncMock())
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_official_locks", {})
    monkeypatch.setattr(
        "shared.notify.pending_media.PENDING_MEDIA_DIR", tmp_path / "pending"
    )
    return bot


def current(bots, status):
    bots.fetch.return_value = (LIVE if status == "start" else ENDED, _user())


async def signal(m, status):
    if status == "start":
        await m._handle_live_signal("777")
    else:
        await m._handle_preparing_signal("777", None)


@pytest.mark.parametrize("path", ["recovery", "poll", "live", "preparing"])
@pytest.mark.parametrize("stale_start", [0, int(_utc(15).timestamp())])
async def test_stale_observation_preserves_ledger_until_newer_session(
    live_env, bots, path, stale_start
):
    now, _, store, _, _, get_session = live_env
    m = monitor_for(live_env)
    async with get_session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="777",
                previous_status="LIVE",
                start_time=START,
                pending_notifications=json.dumps(
                    dict(
                        session_id=f"777:{START}",
                        start_delivery_recorded=True,
                        start_delivered_groups=["1001"],
                        start_delivered_users=["2002"],
                    )
                ),
            )
        )
    await m._load_persisted_states()
    s = m.room_states["777"]
    m.initialized_rooms["777"] = path != "recovery"
    bots.fetch.return_value = (
        _room(status=LiveStatus.LIVE, start_ts=stale_start),
        _user(),
    )
    if path == "recovery":
        assert not await m._initialize_room("777")
    elif path == "poll":
        assert not await m._check_room_status("777")
    else:
        await signal(m, "start" if path == "live" else "end")
    assert (
        s.start_time,
        s.session_id,
        s.start_delivered_groups,
        s.start_delivered_users,
    ) == (START, f"777:{START}", ["1001"], ["2002"])
    assert (await store.list_items(status=None))[1] == 0
    async with get_session() as db:
        row = await db.get(LiveMonitorState, "777")
        assert row.start_time == START and json.loads(row.pending_notifications)[
            "start_delivered_groups"
        ] == ["1001"]
    now[0] = _utc(18, 2)
    later = int(_utc(18).timestamp())
    bots.fetch.return_value = (_room(status=LiveStatus.LIVE, start_ts=later), _user())
    await asyncio.gather(m._check_room_status("777"), m._handle_live_signal("777"))
    assert s.session_id == f"777:{later}"
    assert s.start_delivered_users == []
    bots.send_group_msg.assert_awaited_once()
    assert (await store.list_items(status=None))[1] == 1


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("failure", ["recipient", "part", "no_bot"])
@pytest.mark.parametrize("recovery", ["available", "offline_poll", "offline_signal"])
async def test_official_live_retry_restores_snapshot_targets_and_parts(
    live_env, bots, status, scope, failure, recovery
):
    """旧快照迁移后仍需复核和人工放行，按旧偏移保留正文、原始图和后续文字。"""
    _, _, store, _, dispatcher, get_session = live_env
    groups = ["1001", "group-openid"]
    users = ["user-openid"]
    first = monitor_for(live_env, "end", groups=groups, users=users)
    state = first.room_states["777"]
    if status == "start":
        state.start_delivered_groups = []
        state.start_delivered_users = []
    else:
        state.previous_status = LiveStatus.PREPARING
    remaining = f"{scope}-openid"
    delivered = (
        state.record_start_delivered
        if status == "start"
        else state.record_end_delivered
    )
    if failure != "no_bot":
        delivered("group", "1001")
        delivered(
            "user" if scope == "group" else "group",
            "user-openid" if scope == "group" else "group-openid",
        )
    msg = Message(
        [
            MessageSegment.text("saved-title"),
            MessageSegment.image(b"saved-card"),
            MessageSegment.text("saved-last"),
        ]
    )
    pending = PendingDelivery(
        msg,
        groups if failure == "no_bot" else [remaining] if scope == "group" else [],
        users if failure == "no_bot" else [remaining] if scope == "user" else [],
    )
    if failure == "part":
        getattr(pending, f"{scope}_starts")[remaining] = 1
    setattr(state, f"pending_{status}", True)
    setattr(state, f"pending_{status}_delivery", pending)
    await first._persist_state("777")
    restarted = monitor_for(
        live_env, groups=groups + ["added"], users=users + ["added-user"]
    )
    restarted.initialized_rooms["777"] = False
    await restarted._load_persisted_states()
    restored = restarted.room_states["777"]
    snapshot = getattr(restored, f"pending_{status}_delivery")
    assert snapshot.message == msg
    if recovery != "available":
        bots.fetch.return_value = (None, None)
        assert not await restarted._initialize_room("777")
        if recovery == "offline_signal":
            await signal(restarted, status)
        else:
            assert not await restarted._check_room_status("777")
        assert getattr(restored, f"pending_{status}")
        assert await store.count_pending() == 0
    current(bots, status)
    assert await restarted._initialize_room("777")
    items, n = await store.list_items()
    assert n == 1 and not getattr(restored, f"pending_{status}")
    item = items[0]
    assert {t.target_id: t.part_progress for t in item.targets} == (
        {"1001": 0, "group-openid": 0, "user-openid": 0}
        if failure == "no_bot"
        else {remaining: int(failure == "part")}
    )
    bots.send_group_msg.assert_not_awaited()
    bots.send_to_group.assert_not_awaited()
    bots.send_to_c2c.assert_not_awaited()
    if recovery != "available":
        bots.fetch.return_value = (None, None)
        await dispatcher.release_items([item.id], wait_for_completion=True)
        assert await store.count_pending() == 1
        bots.send_group_msg.assert_not_awaited()
        bots.send_to_group.assert_not_awaited()
        bots.send_to_c2c.assert_not_awaited()
        current(bots, status)
    await dispatcher.release_items([item.id], wait_for_completion=True)
    assert await store.count_pending() == 0
    assert bots.send_group_msg.await_count == int(failure == "no_bot")
    for target, api in (("group", bots.send_to_group), ("user", bots.send_to_c2c)):
        accepted = [call.kwargs["message"][0] for call in api.await_args_list]
        if target != scope and failure != "no_bot":
            assert accepted == []
            continue
        assert [part.type for part in accepted] == (
            ["text"] if failure != "part" else []
        ) + ["file_image", "text"]
        assert accepted[-2].data["content"] == b"saved-card"
        assert accepted[-1].data["text"] == "saved-last"
        if failure != "part":
            assert accepted[0].data["text"] == "saved-title"
    restarted._sender._generate_card_if_needed.assert_not_awaited()
    async with get_session() as db:
        row = await db.get(LiveMonitorState, "777")
        ledger = json.loads(row.pending_notifications)
        assert not ledger.get(f"pending_{status}")
        assert set(ledger[f"{status}_delivered_groups"]) == set(groups)
        assert ledger[f"{status}_delivered_users"] == users


@pytest.mark.parametrize("status", ["start", "end"])
async def test_live_sender_mixes_official_and_onebot_routes_with_card(
    live_env, bots, status, monkeypatch
):
    _, _, store, _, _, _ = live_env
    current(bots, status)
    m = monitor_for(
        live_env,
        status,
        groups=["1001", "group-openid"],
        users=["2002", "user-openid"],
        at_all=True,
    )
    m._sender._generate_card_if_needed = AsyncMock(return_value=b"card")
    prefix = AsyncMock(return_value=Message(MessageSegment.at("all")))
    monkeypatch.setattr(outbound, "resolve_at_all_prefix", prefix)
    assert await m._check_room_status("777")
    bots.send_group_msg.assert_awaited_once()
    bots.send_private_msg.assert_awaited_once()
    group_calls = bots.send_to_group.await_args_list
    assert [c.kwargs["message"][0].type for c in group_calls] == (
        ["text", "text", "file_image", "text"]
        if status == "start"
        else ["text", "file_image", "text"]
    )
    if status == "start":
        assert (
            group_calls[0].kwargs["message"].extract_plain_text()
            == LIVE_AT_ALL_FALLBACK
        )
        assert bots.send_group_msg.await_args.kwargs["message"][0].type == "at"
        prefix.assert_awaited_once()
    else:
        prefix.assert_not_awaited()
    assert (
        bots.send_to_c2c.await_args_list[1].kwargs["message"][0].data["content"]
        == b"card"
    )
    items, n = await store.list_items(status=None)
    assert n == 1
    assert {
        t.target_id: (t.part_progress, t.total_parts, t.had_at_all_prefix)
        for t in items[0].targets
    } == {
        "1001": (1, 1, False),
        "2002": (1, 1, False),
        "user-openid": (3, 3, False),
        "group-openid": (4, 4, True) if status == "start" else (3, 3, False),
    }


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("official", [False, True])
@pytest.mark.parametrize("change", ["later", "middle", "readd"])
async def test_reload_during_delivery(live_env, bots, status, scope, official, change):
    """以目标槽阻止稍后才发送的目标，独立验证删订、换房间对象及部分送达。"""
    _, _, store, limiter, dispatcher, _ = live_env
    current(bots, status)
    channel = CHANNEL_OFFICIAL_QQ if official else CHANNEL_ONEBOT
    ids = ["current", "later", "kept"] if official else ["1001", "1002", "1003"]
    m = monitor_for(
        live_env,
        status,
        groups=ids if scope == "group" else [],
        users=ids if scope == "user" else [],
    )
    m.is_running = False
    m._sender._generate_card_if_needed = AsyncMock(return_value=b"original-image")
    original = m.config.model_copy(deep=True)
    called = asyncio.Event()
    accepted = []

    async def send(**kw):
        target = (
            kw["group_openid" if scope == "group" else "openid"]
            if official
            else str(kw[f"{scope}_id"])
        )
        part = kw["message"][0].type
        accepted.append((target, part))
        if len(accepted) == 1:
            cfg = original.model_copy(deep=True)
            if change == "readd":
                cfg.live_monitor_mapping.clear()
                cfg.live_monitor_user_mapping.clear()
                with patch.object(Config, "from_service", side_effect=[cfg, original]):
                    await m.reload_config()
                    await m.reload_config()
            else:
                mapping = (
                    cfg.live_monitor_mapping
                    if scope == "group"
                    else cfg.live_monitor_user_mapping
                )
                mapping["777"] = ([ids[0]] if change == "later" else []) + [
                    ids[2],
                    "added",
                ]
                with patch.object(Config, "from_service", return_value=cfg):
                    await m.reload_config()
            called.set()

    api = (
        (bots.send_to_group if scope == "group" else bots.send_to_c2c)
        if official
        else (bots.send_group_msg if scope == "group" else bots.send_private_msg)
    )
    api.side_effect = send
    async with AsyncExitStack() as stack:
        for target in ids[1:]:
            await stack.enter_async_context(
                limiter.acquire_slot(channel, scope, target, mode="auto")
            )
        job = asyncio.create_task(m._check_room_status("777"))
        await asyncio.wait_for(called.wait(), timeout=3)
    assert await asyncio.wait_for(job, timeout=5)
    expected = [ids[0]] * (3 if official and change == "later" else 1)
    if change != "readd":
        expected += [ids[2]] * (3 if official else 1)
    assert sorted(t for t, _ in accepted) == sorted(expected)
    items, n = await store.list_items(status=None)
    assert n == 1 and {t.target_id for t in items[0].targets} == set(ids)
    assert next(
        t for t in items[0].targets if t.target_id == ids[0]
    ).part_progress == expected.count(ids[0])
    if change == "readd":
        s = m.room_states["777"]
        assert not s.pending_start and not s.pending_end and not s.session_id
        assert not s.start_delivered_groups and not s.start_delivered_users
    else:
        assert await store.count_pending() == 0


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize("scope", ["group", "user"])
async def test_retry_only_failed_target_without_resending_confirmed_parts(
    live_env, bots, status, scope
):
    _, _, store, _, dispatcher, _ = live_env
    current(bots, status)
    m = monitor_for(
        live_env,
        status,
        groups=["1001", "group-openid"],
        users=["user-openid"],
        at_all=True,
    )
    m._sender._generate_card_if_needed = AsyncMock(return_value=b"original")
    api = bots.send_to_group if scope == "group" else bots.send_to_c2c
    accepted = []

    async def send(**kw):
        seg = kw["message"][0]
        if seg.type == "file_image":
            raise LoggedQQApiError(50055001, "临时失败")
        accepted.append(seg.type)

    api.side_effect = send
    await signal(m, status)
    items, n = await store.list_items()
    assert n == 1
    item = items[0]
    progress = 2 if scope == "group" and status == "start" else 1
    assert accepted == ["text"] * progress
    assert api.await_count == progress + 2
    assert [
        (t.target_id, t.part_progress) for t in item.targets if t.status != "sent"
    ] == [(f"{scope}-openid", progress)]
    m._sender._generate_card_if_needed.reset_mock()
    m._sender.templates.start = "changed"
    m._sender.templates.end = "changed"
    api.reset_mock(side_effect=True)
    await dispatcher.release_items([item.id], wait_for_completion=True, at_all=False)
    assert await store.count_pending() == 0
    assert [c.kwargs["message"][0].type for c in api.await_args_list] == [
        "file_image",
        "text",
    ]
    assert api.await_args_list[0].kwargs["message"][0].data["content"] == b"original"
    refreshed = await store.get_item(item.id)
    target = next(t for t in refreshed.targets if t.target_id == f"{scope}-openid")
    assert (
        target.status,
        target.part_progress,
        target.total_parts,
        target.had_at_all_prefix,
    ) == ("sent", 3, 3, False)
    bots.send_group_msg.assert_awaited_once()
    m._sender._generate_card_if_needed.assert_not_awaited()


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize(
    "case", ["no_bot", "first_ok", "second_ok", "uncertain", "terminal"]
)
async def test_bot_failures_and_independent_recipient(
    live_env, bots, status, case, monkeypatch
):
    _, _, store, _, _, _ = live_env
    current(bots, status)
    m = monitor_for(live_env, status, groups=["1001", "official"], users=["2002"])
    other = SimpleNamespace(send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bots, other])
    if case == "no_bot":
        monkeypatch.setattr(lm_sender_mod, "messaging_bots", lambda: [])
    if case == "second_ok":
        bots.send_group_msg.side_effect = outbound.OneBotActionFailed(retcode=1)
    if case == "uncertain":
        bots.send_group_msg.side_effect = TimeoutError()
    if case == "terminal":
        bots.send_to_group.side_effect = LoggedQQApiError(40034105, "无权限")
    await m._check_room_status("777")
    await m._check_room_status("777")
    items, n = await store.list_items(status=None)
    assert n == 1
    status_by_id = {t.target_id: t.status for t in items[0].targets}
    assert len(status_by_id) == 3
    if case == "no_bot":
        assert set(status_by_id.values()) == {"failed"}
        bots.send_group_msg.assert_not_awaited()
        bots.send_private_msg.assert_not_awaited()
        bots.send_to_group.assert_not_awaited()
        return
    bots.send_group_msg.assert_awaited_once()
    bots.send_private_msg.assert_awaited_once()
    assert other.send_group_msg.await_count == int(case == "second_ok")
    assert status_by_id == {
        "1001": "uncertain" if case == "uncertain" else "sent",
        "2002": "sent",
        "official": "rejected" if case == "terminal" else "sent",
    }
    if case == "terminal":
        bots.send_to_group.assert_awaited_once()


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_concurrent_poll_signal_and_parent_cancellation(
    live_env, bots, status, cancel
):
    _, _, store, _, dispatcher, get_session = live_env
    current(bots, status)
    m = monitor_for(live_env, status, groups=["1001", "1002"])
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_send(**kw):
        if kw["group_id"] == 1002:
            started.set()
            await finish.wait()

    bots.send_group_msg.side_effect = slow_send
    task = asyncio.create_task(signal(m, status))
    await asyncio.wait_for(started.wait(), 3)
    async with get_session() as db:
        row = await db.get(LiveMonitorState, "777")
        assert row.previous_status == ("LIVE" if status == "start" else "PREPARING")
    items, n = await store.list_items(status=None)
    assert n == 1 and len(items[0].targets) == 2
    batch = next(t for t in items[0].targets if t.target_id == "1002").owner_batch_id
    assert batch
    assert await asyncio.wait_for(m._check_room_status("777"), 2)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finish.set()
    if not cancel:
        await task
    await dispatcher.wait_for_batch(batch)
    assert sorted(
        c.kwargs["group_id"] for c in bots.send_group_msg.await_args_list
    ) == [1001, 1002]
    assert sorted(getattr(m.room_states["777"], f"{status}_delivered_groups")) == [
        "1001",
        "1002",
    ]
    assert await store.count_pending() == 0


@pytest.mark.parametrize("path", ["poll", "live", "preparing"])
async def test_end_does_not_flush_or_replay_unconfirmed_start(live_env, bots, path):
    _, service, store, _, _, _ = live_env
    await service.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    m = monitor_for(live_env)
    await m._handle_live_signal("777")
    items, n = await store.list_items()
    assert n == 1
    await service.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    current(bots, "end")
    if path == "poll":
        await m._check_room_status("777")
    else:
        await signal(m, "start" if path == "live" else "end")
    assert m.room_states["777"].previous_status == LiveStatus.PREPARING
    assert m.room_states["777"].last_live_room_info == LIVE
    assert await store.count_pending() == 0
    assert (await store.get_item(items[0].id)).status == "expired"
    assert (await store.list_items(status=None))[1] == 1
    bots.send_group_msg.assert_not_awaited()


@pytest.mark.parametrize("late", ["old_end", "old_start", "new_start"])
async def test_observation_epoch_wins_against_delayed_api(live_env, bots, late):
    m = monitor_for(live_env, "start" if late == "old_end" else "end")
    entered, release = asyncio.Event(), asyncio.Event()
    fresh = LIVE if late == "old_end" else ENDED
    delayed = {
        "old_end": ENDED,
        "old_start": LIVE,
        "new_start": _room(status=LiveStatus.LIVE, start_ts=START + 60),
    }[late]

    async def fetch(_):
        nonlocal fresh
        if not entered.is_set():
            entered.set()
            await release.wait()
            fresh = delayed if late == "new_start" else fresh
            return delayed, _user()
        return fresh, _user()

    bots.fetch.side_effect = fetch
    job = asyncio.create_task(m._check_room_status("777"))
    await entered.wait()
    await m._handle_live_signal("777")
    release.set()
    assert await job
    assert bots.send_group_msg.await_count == (2 if late == "new_start" else 1)
    state = m.room_states["777"]
    assert state.previous_status == (
        LiveStatus.PREPARING if late == "old_start" else LiveStatus.LIVE
    )
    assert state.start_time == START + 60 * int(late == "new_start")


@pytest.mark.parametrize("stale", [0, START - 60])
async def test_manual_release_rechecks_stale_start_and_never_blindly_sends(
    live_env, bots, stale
):
    _, svc, store, _, dispatcher, _ = live_env
    await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    m = monitor_for(live_env)
    await m._check_room_status("777")
    (item,), _ = await store.list_items()
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    bots.fetch.return_value = (_room(status=LiveStatus.LIVE, start_ts=stale), _user())
    await dispatcher.release_items([item.id], wait_for_completion=True)
    bots.send_group_msg.assert_not_awaited()
    assert await store.count_pending() == 1
    current(bots, "start")
    await dispatcher.release_items([item.id], wait_for_completion=True)
    bots.send_group_msg.assert_awaited_once()
    assert m.room_states["777"].start_delivered_groups == ["1001"]


async def test_cross_channel_disconnect_while_live_holds_only_unverified_end(
    live_env, bots
):
    _, svc, store, _, _, _ = live_env
    m = monitor_for(live_env, users=["user-openid"])
    await m._check_room_status("777")
    await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(18))
    current(bots, "end")
    await m._check_room_status("777")
    (item,), _ = await store.list_items()
    assert item.event_type == "live_end"
    assert {t.target_id: t.status for t in item.targets} == {
        "1001": "pending",
        "user-openid": "sent",
    }
    bots.send_group_msg.assert_awaited_once()
    assert bots.send_to_c2c.await_count == 2


async def test_end_while_start_in_flight_captures_late_ack_only(live_env, bots):
    _, _, store, _, _, _ = live_env
    m = monitor_for(live_env)
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(**_):
        entered.set()
        await release.wait()

    bots.send_group_msg.side_effect = send
    job = asyncio.create_task(m._check_room_status("777"))
    await asyncio.wait_for(entered.wait(), 3)
    current(bots, "end")
    try:
        await asyncio.wait_for(m._handle_preparing_signal("777", None), 3)
        assert await store.count_pending() == 0
    finally:
        release.set()
        await job
    bots.send_group_msg.assert_awaited_once()
    (item,), _ = await store.list_items()
    assert item.event_type == "live_end"
    assert [t.target_id for t in item.targets] == ["1001"]


async def test_lost_ledger_write_recovers_from_committed_receipt(live_env, bots):
    _, _, store, _, _, _ = live_env
    m = monitor_for(live_env, groups=["group-openid"])
    m._sender._generate_card_if_needed = AsyncMock(return_value=b"card")
    with patch.object(
        m, "record_manual_delivery", side_effect=RuntimeError("write failed")
    ):
        await m._check_room_status("777")
    (item,), _ = await store.list_items(status=None)
    target = item.targets[0]
    assert (target.status, target.part_progress, target.total_parts) == ("sent", 3, 3)
    restarted = monitor_for(live_env, groups=["group-openid"])
    await restarted._load_persisted_states()
    restarted.initialized_rooms["777"] = False
    assert await restarted._initialize_room("777")
    assert restarted.room_states["777"].start_delivered_groups == ["group-openid"]
    assert bots.send_to_group.await_count == 3
    current(bots, "end")
    assert await restarted._check_room_status("777")
    assert restarted.room_states["777"].end_delivered_groups == ["group-openid"]


@pytest.mark.parametrize("status", ["start", "end"])
async def test_cancel_after_staging_rolls_back_event_and_cursor(live_env, bots, status):
    _, _, store, _, _, get_session = live_env
    current(bots, status)
    m = monitor_for(live_env, status)
    state = m.room_states["777"]
    prior = state.previous_status
    await m._persist_state("777")
    with patch.object(m._state_store, "persist", side_effect=asyncio.CancelledError()):
        with pytest.raises(asyncio.CancelledError):
            await signal(m, status)
    assert state.previous_status == prior
    assert (await store.list_items(status=None))[1] == 0
    async with get_session() as db:
        assert (await db.get(LiveMonitorState, "777")).previous_status == prior.name
    bots.send_group_msg.assert_not_awaited()
    assert await m._check_room_status("777")
    bots.send_group_msg.assert_awaited_once()


async def test_user_only_room_is_polled(live_env, bots):
    m = monitor_for(live_env, groups=[], users=["2002"])
    m.config.live_monitor_mapping.clear()
    assert m._configured_room_ids() == ["777"]
    assert await m._check_room_status("777")
    bots.send_private_msg.assert_awaited_once()
    assert m.room_states["777"].start_delivered_users == ["2002"]


async def test_failed_target_ids_splits_groups_and_users(live_env, bots):
    _, _, store, _, _, _ = live_env
    m = monitor_for(live_env, groups=["1", "2"], users=["9"])

    async def send_group(group_id, *_, **__):
        if group_id == "2":
            raise RuntimeError("temporary failure")

    with (
        patch.object(lm_sender_mod, "send_group", side_effect=send_group) as group,
        patch.object(
            lm_sender_mod, "send_user", side_effect=RuntimeError("temporary failure")
        ) as user,
    ):
        assert await m._check_room_status("777")
    (item,), _ = await store.list_items()
    assert {
        (t.target_type, t.target_id) for t in item.targets if t.status == "failed"
    } == {("group", "2"), ("user", "9")}
    assert sorted(call.args[0] for call in group.await_args_list) == ["1", "2", "2"]
    assert user.await_count == 2
    assert m.room_states["777"].start_delivered_groups == ["1"]


async def test_missed_end_followed_by_new_live_rejects_inflight_end(live_env, bots):
    m = monitor_for(live_env, "end")
    fetched, release = asyncio.Event(), asyncio.Event()
    newer = _room(status=LiveStatus.LIVE, start_ts=START + 60)

    async def fetch(_):
        if not fetched.is_set():
            fetched.set()
            await release.wait()
            return ENDED, _user()
        return newer, _user()

    bots.fetch.side_effect = fetch
    late = asyncio.create_task(m._handle_preparing_signal("777", None))
    await fetched.wait()
    await m._check_room_status("777")
    release.set()
    await late
    state = m.room_states["777"]
    assert state.previous_status == LiveStatus.LIVE and state.start_time == START + 60
    assert not state.end_delivered_groups
    bots.send_group_msg.assert_awaited_once()


@pytest.mark.parametrize("path", ["poll", "live"])
async def test_new_live_expires_pending_end_only_for_trusted_later_start(
    live_env, bots, path
):
    _, svc, store, _, _, _ = live_env
    m = monitor_for(live_env, "end")
    await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    current(bots, "end")
    await m._check_room_status("777")
    (item,), _ = await store.list_items()
    assert item.event_type == "live_end"
    await svc.record_channel_connected(CHANNEL_ONEBOT, at=_utc(17, 30))
    for start in (0, START - 60, START):
        bots.fetch.return_value = (
            _room(status=LiveStatus.LIVE, start_ts=start),
            _user(),
        )
        await m._check_room_status("777")
        assert (await store.get_item(item.id)).status == "pending"
        assert m.room_states["777"].start_delivered_groups == ["1001"]
    bots.fetch.return_value = (
        _room(status=LiveStatus.LIVE, start_ts=int(_utc(17, 45).timestamp())),
        _user(),
    )
    if path == "live":
        await m._handle_live_signal("777")
    else:
        assert await m._check_room_status("777")
    assert (await store.get_item(item.id)).status == "expired"
    bots.send_group_msg.assert_awaited_once()


async def test_legacy_offset_without_segments_does_not_block_new_recipient(
    live_env, bots
):
    from plugins.live_monitor.push_handler import build_live_enqueue_request
    from shared.push import PlannedTarget

    _, _, store, _, dispatcher, _ = live_env
    m = monitor_for(live_env, groups=["1001", "partial"])
    m.room_states["777"].begin_session(START)
    m.room_states["777"].previous_status = LiveStatus.LIVE
    m._sender._generate_card_if_needed = AsyncMock(return_value=b"new-card")
    request = build_live_enqueue_request(
        room_id="777",
        status="start",
        session_id=f"777:{START}",
        start_time=START,
        streamer_name="测试主播",
        enqueue_reason="live_recovery",
        targets=[
            PlannedTarget("group", "1001"),
            PlannedTarget("group", "partial", part_progress=1),
        ],
        event_time=_utc(17),
        event_time_reliable=True,
        observed_at=_utc(18),
        at_all_configured=False,
        room_info=LIVE,
        user_info=_user(),
    )
    result = await store.enqueue(request)
    for _ in range(2):
        await dispatcher.release_items([result.item_id], wait_for_completion=True)
    kept = await store.get_item(result.item_id)
    assert kept.status == "pending"
    assert {t.target_id: t.part_progress for t in kept.targets} == {
        "1001": 1,
        "partial": 1,
    }
    bots.send_group_msg.assert_awaited_once()
    bots.send_to_group.assert_not_awaited()
