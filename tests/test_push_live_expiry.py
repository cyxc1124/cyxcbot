"""Live expiry and original recipient evidence across room number aliases."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_decisions import plan
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_target_identity import _live_target

from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState, PushSubscriptionState
from shared.push import PushQueueStore
from shared.push.live_sources import (
    live_state_scope,
    merge_live_states,
    project_live_subscription,
)


@pytest.mark.parametrize("owner", ["777", "0777"])
@pytest.mark.parametrize("prefix", ["777", "0777"])
async def test_live_expiry_matches_room_and_session_independently(
    isolated_push_db, owner, prefix
):
    store = PushQueueStore()
    start = (await store.enqueue(plan("live_start", owner, f"{prefix}:123"))).item_id
    end = (await store.enqueue(plan("live_end", owner, f"{prefix}:123"))).item_id
    stale = (await store.enqueue(plan("live_start", owner, f"{prefix}:1234"))).item_id
    other = (await store.enqueue(plan("live_start", "1777", "1777:1234"))).item_id

    assert (
        await store.expire_by_source(
            "live_monitor",
            "777",
            ["live_start", "live_end"],
            reason="新场次",
            exclude_event_id="777:123",
        )
        == 1
    )
    assert (await store.get_item(stale)).status == "expired"
    current = await store.get_item(start)
    assert (current.status, current.source_key, current.event_id) == (
        "pending",
        owner,
        f"{prefix}:123",
    )
    assert (
        await store.expire_by_source(
            "live_monitor", "00777", ["live_start"], reason="本场已下播"
        )
        == 1
    )
    assert (await store.get_item(start)).status == "expired"
    assert (await store.get_item(end)).status == "pending"
    assert (await store.get_item(other)).status == "pending"


async def test_non_live_expiry_keeps_exact_source_and_event_ids(isolated_push_db):
    store = PushQueueStore()
    first = (await store.enqueue(plan("dynamic", "0777", "777:122"))).item_id
    second = (await store.enqueue(plan("dynamic", "777", "0777:123"))).item_id
    assert (
        await store.expire_by_source(
            "dynamic_monitor",
            "777",
            ["dynamic"],
            reason="失效",
            exclude_event_id="777:123",
        )
        == 1
    )
    assert (await store.get_item(first)).status == "pending"
    assert (await store.get_item(second)).status == "expired"


@pytest.mark.parametrize("rejoined", [False, True])
@pytest.mark.parametrize(
    "record", [{"start_delivery_recorded": True}, {}], ids=["marked", "legacy"]
)
async def test_imported_start_evidence_requires_original_recipient_and_kind(
    isolated_push_db, rejoined, record
):
    session, _ = isolated_push_db
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("777", "1001", "1002", users=["1001", "1002"]),
                _live_target("0777", "01002", users=["01001"]),
                LiveMonitorState(
                    room_id="0777",
                    start_time=123,
                    updated_at=utcnow() - timedelta(minutes=1),
                    pending_notifications=json.dumps(
                        {
                            "session_id": "0777:123",
                            **record,
                            "start_delivered_groups": ["1001", "1002"],
                            "start_delivered_users": ["1001", "1002"],
                        }
                    ),
                ),
                LiveMonitorState(
                    room_id="777", start_time=123, pending_notifications="{}"
                ),
            ]
        )
        if rejoined:
            db.add(
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key="777",
                    members={"group:1002": "new", "user:1001": "new"},
                )
            )

    for _ in range(2):
        async with session() as db, db.begin():
            rows = {
                r.room_id: r
                for r in await db.scalars(
                    select(LiveMonitorState).where(live_state_scope(["777"]))
                )
            }
            await merge_live_states(db, rows, ["777"])
            data = json.loads(rows["777"].pending_notifications)
            assert data.get("start_delivered_groups", []) == (
                [] if rejoined else ["1002"]
            )
            assert data.get("start_delivered_users", []) == (
                [] if rejoined else ["1001"]
            )
            assert data.get("start_subscriptions", {}) == (
                {} if rejoined else {"group:1002": "", "user:1001": ""}
            )


async def test_alias_claim_and_retained_receipt_check_original_mapping(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        db.add_all([_live_target("777", "1001", "1002"), _live_target("0777", "1002")])
    item = (await store.enqueue(plan("live_start", groups=("1001", "1002")))).item_id
    for target in (await store.get_item(item)).targets:
        async with session() as db:
            assert await project_live_subscription(db, "0777", target) == (
                target.target_id == "1002"
            )
        await store.mark_target_outcome(item, "group", target.target_id, status="sent")
    await store.finalize_item_after_attempt(item)
    key = "bilibili:live_start:777:777:123"
    assert [t.target_id for t in (await store.get_by_dedupe_key(key)).targets] == [
        "1002"
    ]
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    assert [t.target_id for t in (await store.get_by_dedupe_key(key)).targets] == [
        "1002"
    ]
