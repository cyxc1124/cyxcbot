"""旧分段进度只能用于续传，只有正文回执才能确认送达。"""

import json
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_push_legacy_time import plugin as plugin
from test_push_queue import isolated_push_db as isolated_push_db

from shared.db.models import LiveMonitorState
from shared.notify.delivery import DeliveryJournal, PendingDelivery, send_pending_target
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push import PushQueueStore, build_request_from_legacy_dynamic_entry
from utils.bilibili_api import LiveStatus


@pytest.mark.parametrize(
    "first,second,expected",
    [
        ("sent", None, "sent"),
        ("rejected", None, "rejected"),
        ("uncertain", None, "uncertain"),
        ("in_flight", None, "uncertain"),
        ("sent", "sent", "sent"),
        ("sent", "in_flight", "uncertain"),
        ("sent", "uncertain", "uncertain"),
        ("sent", "rejected", "rejected"),
        ("uncertain", "rejected", "rejected"),
        ("rejected", "in_flight", "rejected"),
    ],
)
@pytest.mark.parametrize("kind", ["group", "user"])
def test_alias_stop_is_independent_of_spelling_and_order(kind, first, second, expected):
    other = "group" if kind == "user" else "user"
    for order in ((first, second), (second, first)):
        raw = PendingDelivery(Message("body"), ["1001"], ["1001"]).to_data()
        for target, state in zip(("01001", "001001"), order):
            key = f"{kind}:{target}"
            if state == "in_flight":
                raw["in_flight"] = key
            elif state:
                raw.setdefault("outcomes", {})[key] = state
        restored = PendingDelivery.from_data(raw)
        assert restored.outcomes == {f"{kind}:1001": expected}
        assert not getattr(restored, f"{kind}s")
        assert getattr(restored, f"{other}s") == ["1001"]
        for snapshot in (raw, restored.to_data()):
            request = build_request_from_legacy_dynamic_entry(
                "100", dict(snapshot, dynamic_id=900)
            )
            assert [
                (t.target_type, t.target_id, t.status) for t in request.targets
            ] == [(kind, "1001", expected), (other, "1001", "pending")]


@pytest.mark.parametrize(
    "outcome,expected",
    [(None, "uncertain"), ("sent", "uncertain"), ("rejected", "rejected")],
)
def test_conflicting_alias_cursors_never_authorize_resume(outcome, expected):
    body = (
        Message("first") + MessageSegment.image("photo") + MessageSegment.text("last")
    )
    raw = PendingDelivery(
        body,
        ["OPENID"],
        [],
        group_starts={" OPENID": 1, "OPENID": 2, "02002": 1, "2002": 2},
        outcomes={"group:OPENID": outcome} if outcome else {},
    ).to_data()
    restored = PendingDelivery.from_data(raw)
    assert not restored.groups
    assert restored.outcomes == {"group:OPENID": expected}
    assert restored.group_starts["OPENID"] == 2
    for snapshot in (raw, restored.to_data()):
        request = build_request_from_legacy_dynamic_entry(
            "100", dict(snapshot, dynamic_id=900)
        )
        (target,) = request.targets
        assert (target.status, target.part_progress) == (expected, 2)


@pytest.mark.parametrize(
    "target,offset,expected",
    [
        ("1001", 1, "sent"),
        ("1001", 2, "uncertain"),
        ("OPENID", 0, "sent"),
        ("OPENID", 1, "uncertain"),
        ("OPENID", 2, "sent"),
        ("OPENID", 3, "uncertain"),
    ],
)
def test_alias_confirmation_must_match_snapshot_layout(target, offset, expected):
    alias = "01001" if target == "1001" else " OPENID"
    raw = PendingDelivery(
        Message("body"),
        [target],
        [],
        at_all=True,
        group_starts={alias: offset},
        outcomes={f"group:{target}": "sent"},
    ).to_data()
    restored = PendingDelivery.from_data(raw)
    assert restored.outcomes == {f"group:{target}": expected}
    assert not restored.groups
    for snapshot in (raw, restored.to_data()):
        request = build_request_from_legacy_dynamic_entry(
            "100", dict(snapshot, dynamic_id=900)
        )
        (member,) = request.targets
        assert (member.status, member.part_progress) == (expected, offset)


@pytest.mark.parametrize("kind", ["group", "user"])
@pytest.mark.parametrize("target", ["1001", "OPENID"])
@pytest.mark.parametrize("extra", [0, 1])
async def test_end_cursor_without_result_stops_before_submit(
    isolated_push_db, kind, target, extra
):
    cursor = 1 + int(kind == "group" and target == "OPENID") + extra
    pending = PendingDelivery(Message("body"), [], [], at_all=True)
    getattr(pending, f"{kind}s").append(target)
    alias = "01001" if target == "1001" else target
    getattr(pending, f"{kind}_starts")[alias] = cursor
    raw = pending.to_data()
    pending = PendingDelivery.from_data(raw)
    submit = AsyncMock()
    saved = []

    async def persist():
        saved.append(pending.to_data())

    result = await send_pending_target(
        kind,
        target,
        submit,
        journal=DeliveryJournal(pending, persist),
        on_part_sent=None,
    )
    submit.assert_not_awaited()
    assert result.outcome == "uncertain"
    (snapshot,) = saved
    restored = PendingDelivery.from_data(snapshot)
    assert not restored.groups and not restored.users
    assert restored.outcomes == {f"{kind}:{target}": "uncertain"}
    assert getattr(restored, f"{kind}_starts") == {target: cursor}

    # 直接导入旧快照和导入已重试的快照都要保留原进度和止发决定。
    store = PushQueueStore()
    for entry in (raw, snapshot):
        request = build_request_from_legacy_dynamic_entry(
            "100", dict(entry, dynamic_id=900, is_pinned=kind == "group")
        )
        (plan,) = request.targets
        assert (plan.status, plan.part_progress) == ("uncertain", cursor)
        item = (await store.enqueue(request)).item_id
        await store.recover_interrupted_items()
        (row,) = (await store.get_item(item)).targets
        assert row.status == "uncertain" and row.sent_at is None
        assert row.part_progress == cursor
        assert not (await store.claim_for_release([item], batch_id=100))[0]


@pytest.mark.parametrize("received", [0, 1, 2])
async def test_return_without_final_callback_is_not_a_receipt(received):
    pending = PendingDelivery(Message("body"), ["OPENID"], [], at_all=True)

    async def submit(*, on_part_sent):
        for part in range(1, received + 1):
            await on_part_sent(part)

    result = await send_pending_target(
        "group",
        "OPENID",
        submit,
        journal=DeliveryJournal(pending, AsyncMock()),
        on_part_sent=None,
    )
    outcome = "sent" if received == 2 else "uncertain"
    assert result.outcome == outcome
    assert pending.outcomes == {"group:OPENID": outcome}
    assert pending.group_starts.get("OPENID", 0) == received
    assert not pending.in_flight


async def test_resume_after_reminder_but_not_just_to_skip_missing_media():
    body = Message("body") + MessageSegment(MISSING_PENDING_MEDIA, {})
    pending = PendingDelivery(
        body,
        ["OPENID"],
        ["OPENID"],
        at_all=True,
        group_starts={"OPENID": 1},
        user_starts={"OPENID": 1},
    )
    request = build_request_from_legacy_dynamic_entry(
        "100", dict(pending.to_data(), dynamic_id=900)
    )
    assert [(t.target_type, t.status) for t in request.targets] == [
        ("group", "pending"),
        ("user", "uncertain"),
    ]
    journal = DeliveryJournal(pending, AsyncMock())

    async def send_body(*, on_part_sent):
        await on_part_sent(2)
        await on_part_sent(3)

    group = await send_pending_target(
        "group", "OPENID", send_body, journal=journal, on_part_sent=None
    )
    assert group.success
    skip = AsyncMock()
    user = await send_pending_target(
        "user", "OPENID", skip, journal=journal, on_part_sent=None
    )
    skip.assert_not_awaited()
    assert user.outcome == "uncertain"
    assert pending.user_starts == {"OPENID": 1}


async def test_dynamic_resume_uses_same_cursor_for_check_and_submit(
    plugin, monkeypatch
):
    sender = plugin("dynamic_monitor", "sender")
    body = (
        Message("first")
        + MessageSegment(MISSING_PENDING_MEDIA, {})
        + MessageSegment.text("last")
    )
    raw = PendingDelivery(
        body,
        [" OPENID "],
        [" OPENID "],
        group_starts={"OPENID": 1},
        user_starts={" OPENID ": 2},
    ).to_data()
    pending = PendingDelivery.from_data(raw)
    submitted = []

    async def submit(target, message, *, start, on_part_sent, **kwargs):
        submitted.append(start)
        for part in range(start + 1, 4):
            await on_part_sent(part)

    monkeypatch.setattr(sender, "send_group", submit)
    monkeypatch.setattr(sender, "send_user", submit)
    result = await sender.DynamicSender().send_message(
        pending.message,
        pending.groups,
        pending.users,
        group_starts=pending.group_starts,
        user_starts=pending.user_starts,
        journal=DeliveryJournal(pending, AsyncMock()),
    )
    assert submitted == [1, 2]
    assert result.all_succeeded
    assert pending.outcomes == {"group:OPENID": "sent", "user:OPENID": "sent"}


@pytest.mark.parametrize("status", ["start", "end"])
async def test_live_end_cursor_preserves_stop_not_delivery(
    isolated_push_db, plugin, monkeypatch, status
):
    factory, _ = isolated_push_db
    store = plugin("live_monitor")
    sender = plugin("live_monitor", "sender")
    caller = plugin("live_monitor", "notification_delivery")
    monkeypatch.setattr(store, "get_session", factory)
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])
    submit = AsyncMock()
    monkeypatch.setattr(sender, "send_group", submit)
    pending = PendingDelivery(Message("body"), ["1001"], [], group_starts={"1001": 1})
    prefix = f"pending_{status}"
    payload = {prefix: True, f"{prefix}_delivery": pending.to_data()}
    async with factory() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100", start_time=123, pending_notifications=json.dumps(payload)
            )
        )

    ledger = store.LiveMonitorStateStore()
    state = store.LiveRoomState(room_id=100)
    await ledger.load({"100": state}, ["100"])
    state.previous_status = (
        LiveStatus.LIVE if status == "start" else LiveStatus.PREPARING
    )
    delivery = caller.LiveNotificationDelivery(
        sender.LiveNotificationSender(),
        get_group_mapping=lambda: {"100": ["1001"]},
        get_user_mapping=lambda: {},
        get_at_all=lambda: {},
        persist_state=lambda room: ledger.persist(room, state),
    )
    await delivery.retry_prepared("100", state)
    submit.assert_not_awaited()
    async with factory() as db:
        row = await db.get(LiveMonitorState, "100")
        data = json.loads(row.pending_notifications)
    assert data[f"{status}_stopped"] == {"group:1001": "uncertain"}
    assert not data.get(f"{status}_delivered_groups")
