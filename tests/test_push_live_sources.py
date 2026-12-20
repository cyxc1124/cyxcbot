"""Cross-restart checks for imported live aliases and subscription handoff."""

import json
from datetime import timedelta

import pytest
from nonebot.adapters.onebot.v11 import Message
from sqlalchemy import select
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_target_identity import _live_target

from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState, PushSubscriptionState
from shared.notify.delivery import PendingDelivery
from shared.push import PlannedTarget, PushEnqueueRequest, PushQueueStore
from shared.push.live_sources import (
    live_sources,
    live_state_scope,
    merge_live_states,
    project_live_subscription,
    route_live_item,
)


def _pending(message, groups, at_all=False):
    data = dict(session_id="777:123", pending_start=True, pending_start_groups=groups)
    if message:
        data["pending_start_delivery"] = PendingDelivery(
            Message(message), groups, [], at_all=at_all
        ).to_data()
    return json.dumps(data)


@pytest.mark.parametrize("variant", ["body", "prefix", "missing", "empty", "mixed"])
async def test_alias_legacy_recovery_keeps_original_envelope(isolated_push_db, variant):
    session, _ = isolated_push_db
    store = PushQueueStore()
    empty = variant == "empty"
    body = {"prefix": "A", "missing": None}.get(variant, "B")
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("0777", "1002", "1003"),
                _live_target("777", "1001"),
                LiveMonitorState(
                    room_id="0777",
                    previous_status="LIVE",
                    start_time=123,
                    updated_at=utcnow() - timedelta(minutes=1),
                    pending_notifications=_pending(
                        body,
                        ["01002", "1003"] if variant == "mixed" else ["01002"],
                        variant == "prefix",
                    ),
                ),
                LiveMonitorState(
                    room_id="777",
                    previous_status="PREPARING" if empty else "LIVE",
                    start_time=None if empty else 123,
                    pending_notifications="{}" if empty else _pending("A", ["1001"]),
                ),
            ]
        )
        if variant == "mixed":
            db.add(
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key="0777",
                    members={"group:1002": "", "group:1003": "rejoined"},
                )
            )

    for attempt in range(3):
        async with session() as db, db.begin():
            assert await live_sources(db, ["0777", "777"]) == {"777": "777"}
            rows = {
                r.room_id: r
                for r in await db.scalars(
                    select(LiveMonitorState).where(live_state_scope(["777"]))
                )
            }
            await merge_live_states(db, rows, ["777"])
            current = rows["777"]
            assert (current.previous_status, current.start_time) == ("LIVE", 123)
            data = json.loads(current.pending_notifications)
            if not empty and not attempt:
                assert data["pending_start_groups"] == ["1001"]
                assert (
                    data["pending_start_delivery"]["message"][0]["data"]["text"] == "A"
                )
                current.pending_notifications = json.dumps({"session_id": "777:123"})
            else:
                assert not data.get("pending_start")
            if variant == "mixed":
                remaining = json.loads(rows["0777"].pending_notifications)
                assert remaining["pending_start_groups"] == ["1003"]
        (item,), _ = await store.list_items()
        assert item.source_key == "0777"
        assert [t.target_id for t in item.targets] == ["1002"]
        assert item.at_all_configured == (variant == "prefix")
        if body:
            assert json.loads(item.payload_json)["segments"][0]["data"]["text"] == body
        else:
            async with session() as db:
                assert not await route_live_item(db, item)


async def test_alias_claim_and_cleaned_receipt_keep_original_subscription(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        for key in ("777", "0777"):
            db.add(_live_target(key, "1001"))
            db.add(
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key=key,
                    members={"group:1001": key},
                )
            )
    item = (
        await store.enqueue(
            PushEnqueueRequest(
                "bilibili",
                "live_monitor",
                "live_start",
                "0777",
                "0777:123",
                "live_recovery",
                [PlannedTarget("group", "1001")],
            )
        )
    ).item_id
    claim = (await store.get_item(item)).targets[0]
    async with session() as db:
        assert await project_live_subscription(db, "0777", claim)
        assert claim.subscription_id == "777"
    assert (await store.get_item(item)).targets[0].subscription_id == "0777"
    await store.mark_target_outcome(item, "group", "1001", status="sent")
    await store.finalize_item_after_attempt(item)
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    key = "bilibili:live_start:777:777:123"
    receipt = await store.get_by_dedupe_key(key)
    assert [(t.status, t.subscription_id) for t in receipt.targets] == [("sent", "777")]
    async with session() as db, db.begin():
        original = await db.get(PushSubscriptionState, ("live_monitor", "0777"))
        original.members = {"group:1001": "rejoined"}
    assert not (await store.get_by_dedupe_key(key)).targets
    assert await store.get_by_dedupe_key(key + "4") is None


async def test_ignore_does_not_block_an_existing_disjoint_snapshot(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ids = []
    for key, recipient in (("0777", "1001"), ("777", "1002")):
        async with session() as db, db.begin():
            db.add(_live_target(key, recipient))
        item = await store.enqueue(
            PushEnqueueRequest(
                "bilibili",
                "live_monitor",
                "live_start",
                key,
                "777:123",
                "live_recovery",
                [PlannedTarget("group", recipient)],
            )
        )
        ids.append(item.item_id)
    assert (await store.ignore_items([ids[0]]))[0] == [ids[0]]
    await store.claim_for_release([ids[1]], batch_id=11)
    async with session() as db:
        assert await route_live_item(db, await store.get_item(ids[1]))
