"""旧监控按目标持久化，取消、数据库故障和别名合并不能让停止决定失效。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_push_legacy_time import plugin as plugin
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_target_identity import _live_target

from shared.adapter.qq_errors import LoggedQQApiError, QQDeliveryUncertainError
from shared.db.models import DynamicMonitorState, LiveMonitorState
from shared.notify.delivery import DeliveryJournal, PendingDelivery, send_pending_target
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push import (
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_live_entry,
)
from utils.bilibili_api import LiveStatus


@pytest.mark.parametrize("event", ["dynamic", "pinned", "start", "end"])
@pytest.mark.parametrize("outcome", ["sent", "uncertain", "rejected"])
@pytest.mark.parametrize("interrupt", ["later", "saving", "failure"])
async def test_persist_before_next_recipient(
    isolated_push_db, plugin, monkeypatch, event, outcome, interrupt
):
    factory, _ = isolated_push_db
    dynamic = event in ("dynamic", "pinned")
    name = "dynamic_monitor" if dynamic else "live_monitor"
    store = plugin(name)
    sender = plugin(name, "sender")
    monkeypatch.setattr(store, "get_session", factory)
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()], raising=False)
    # 同一个 OpenID 的群和私聊仍是两个不同目标。
    groups, users = ["OPENID"], ["OPENID", "LATER"]
    pending = PendingDelivery(Message("first"), groups, users)
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def send(kind, target, *, on_part_sent):
        sent.append((kind, target))
        if kind == "group":
            if outcome == "rejected":
                raise LoggedQQApiError(40054013, "拒收")
            if outcome == "uncertain":
                raise QQDeliveryUncertainError(40054013)
        if target == "LATER":
            raise asyncio.CancelledError
        await on_part_sent(1)

    async def group(target, message, *, on_part_sent, **kwargs):
        await send("group", target, on_part_sent=on_part_sent)

    async def user(target, message, *, on_part_sent, **kwargs):
        await send("user", target, on_part_sent=on_part_sent)

    async def before_save():
        if not pending.outcomes:
            return
        if interrupt == "failure":
            raise OSError("cannot commit")
        if interrupt == "saving":
            entered.set()
            await release.wait()

    monkeypatch.setattr(sender, "send_group", group)
    monkeypatch.setattr(sender, "send_user", user)
    if dynamic:
        module = plugin(name, name)
        monitor = module.DynamicMonitor(
            module.Config(
                dynamic_monitor_mapping={"100": groups},
                dynamic_monitor_user_mapping={"100": users},
            )
        )
        monitor.sender = sender.DynamicSender()
        pinned = event == "pinned"
        monitor._pending_targets["100", 900, pinned] = pending
        save = monitor._persist_state

        async def persist(*args, **kwargs):
            await before_save()
            await save(*args, **kwargs)

        monitor._persist_state = persist
        delivery = monitor._send_dynamic_notification(
            "100", SimpleNamespace(id=900), pinned
        )
    else:
        module = plugin(name, "notification_delivery")
        ledger = store.LiveMonitorStateStore()
        state = store.LiveRoomState(room_id=100, start_time=123)
        state.previous_status = (
            LiveStatus.LIVE if event == "start" else LiveStatus.PREPARING
        )
        setattr(state, f"pending_{event}", True)
        setattr(state, f"pending_{event}_delivery", pending)

        async def persist(room):
            await before_save()
            await ledger.persist(room, state)

        caller = module.LiveNotificationDelivery(
            sender.LiveNotificationSender(),
            get_group_mapping=lambda: {"100": groups},
            get_user_mapping=lambda: {"100": users},
            get_at_all=lambda: {},
            persist_state=persist,
        )
        delivery = caller.retry_prepared("100", state)

    task = asyncio.create_task(delivery)
    if interrupt == "saving":
        await asyncio.wait_for(entered.wait(), timeout=3)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
    with pytest.raises(OSError if interrupt == "failure" else asyncio.CancelledError):
        await task

    expected = "uncertain" if interrupt == "failure" else outcome
    assert sent == [("group", "OPENID")] + (
        [("user", "OPENID"), ("user", "LATER")] if interrupt == "later" else []
    )
    async with factory() as db:
        if dynamic:
            row = await db.get(DynamicMonitorState, "100")
            (snap,) = json.loads(row.pending_deliveries)
            request = build_request_from_legacy_dynamic_entry("100", snap)
        else:
            row = await db.get(LiveMonitorState, "100")
            data = json.loads(row.pending_notifications)
            snap = data[f"pending_{event}_delivery"]
            request = build_request_from_legacy_live_entry(
                "100", event, snap, session_id="100:123", start_time=123
            )
            if interrupt != "failure":
                if outcome == "sent":
                    assert data[f"{event}_delivered_groups"] == ["OPENID"]
                else:
                    assert data[f"{event}_stopped"] == {"group:OPENID": outcome}
                    assert not data.get(f"{event}_delivered_groups")
    targets = {
        (t.target_type, t.target_id): (t.status, t.part_progress)
        for t in request.targets
    }
    assert targets == {
        ("group", "OPENID"): (expected, int(expected == "sent")),
        ("user", "OPENID"): ("sent", 1) if interrupt == "later" else ("pending", 0),
        ("user", "LATER"): ("pending", 0),
    }
    for _ in range(2):
        restored = PendingDelivery.from_data(snap)
        assert restored.outcomes["group:OPENID"] == expected
        assert not restored.groups
        assert restored.users == (["LATER"] if interrupt == "later" else users)
        snap = restored.to_data()


@pytest.mark.parametrize("event", ["start", "end"])
@pytest.mark.parametrize("outcome", ["sent", "uncertain", "rejected", "in_flight"])
async def test_alias_ledger_excludes_only_matching_recipient(
    isolated_push_db, plugin, monkeypatch, event, outcome
):
    factory, _ = isolated_push_db
    module = plugin("live_monitor")
    monkeypatch.setattr(module, "get_session", factory)
    store = module.LiveMonitorStateStore()
    prefix = f"pending_{event}"
    pending = PendingDelivery(
        Message("body"),
        ["1001", "1002"],
        ["1001"],
        group_starts={"OPENID": 1},
        outcomes={"group:OPENID": "uncertain"},
    )
    active = {prefix: True, f"{prefix}_delivery": pending.to_data()}
    if outcome == "sent":
        old = {f"{event}_delivered_groups": ["01001"]}
    elif outcome == "in_flight":
        interrupted = PendingDelivery(
            Message("body"), ["1001"], [], in_flight="group:1001"
        )
        old = {prefix: True, f"{prefix}_delivery": interrupted.to_data()}
    else:
        old = {f"{event}_stopped": {"group:1001": outcome}}
    async with factory() as db, db.begin():
        for room, data in (("777", active), ("0777", old)):
            db.add(_live_target(room, "1001", "1002", users=["1001"]))
            db.add(
                LiveMonitorState(
                    room_id=room, start_time=123, pending_notifications=json.dumps(data)
                )
            )
    for _ in range(2):
        state = module.LiveRoomState(room_id=777)
        await store.load({"777": state}, ["777"])
        restored = getattr(state, f"{prefix}_delivery")
        assert restored.groups == ["1002"]
        assert restored.users == ["1001"]
        assert restored.group_starts == {"OPENID": 1}
        assert restored.outcomes["group:OPENID"] == "uncertain"
        await store.persist("777", state)


@pytest.mark.parametrize("target", ["1234", "OPENID"])
@pytest.mark.parametrize("with_text", [True, False])
async def test_missing_media_without_text_is_not_a_receipt(target, with_text):
    body = Message(MessageSegment(MISSING_PENDING_MEDIA, {}))
    if with_text:
        body += Message("still available")
    pending = PendingDelivery(body, [target], [], at_all=True)
    saved = []

    async def save():
        saved.append(pending.to_data())

    async def submit(*, on_part_sent):
        assert with_text
        await on_part_sent(1 if target.isnumeric() else 3)

    result = await send_pending_target(
        "group",
        target,
        submit,
        journal=DeliveryJournal(pending, save),
        on_part_sent=None,
    )
    if with_text:
        assert result.success and saved[-1]["outcomes"] == {f"group:{target}": "sent"}
    else:
        assert result is None and not saved and not pending.outcomes


@pytest.mark.parametrize("cancel_at", [0, 1, 2])
async def test_repeated_cancel_while_writing_known_progress(cancel_at):
    pending = PendingDelivery(Message("body"), ["OPENID"], [], at_all=True)
    started = asyncio.Event()
    release = asyncio.Event()
    saved = []

    async def save():
        if len(saved) == cancel_at:
            started.set()
            await release.wait()
        saved.append(json.dumps(pending.to_data()))

    async def submit(*, on_part_sent):
        await on_part_sent(1)
        await on_part_sent(2)

    task = asyncio.create_task(
        send_pending_target(
            "group",
            "OPENID",
            submit,
            journal=DeliveryJournal(pending, save),
            on_part_sent=None,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=3)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    restored = PendingDelivery.from_data(json.loads(saved[-1]))
    assert restored.group_starts.get("OPENID", 0) == cancel_at
    assert restored.groups == ([] if cancel_at == 2 else ["OPENID"])
    assert restored.outcomes == ({"group:OPENID": "sent"} if cancel_at == 2 else {})
