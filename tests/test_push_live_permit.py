"""A late import for another spelling must stop only the overlapping recipient."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_target_identity import _live_target

from shared.db.models import PushAttempt
from shared.push import PlannedTarget, PushEnqueueRequest, queue_store


@pytest.mark.parametrize("event", ["live_start", "live_end"])
@pytest.mark.parametrize(
    "change",
    [
        "confirmed",
        "pending",
        "rollback",
        "other_session",
        "other_direction",
        "other_member",
    ],
)
async def test_late_live_alias_after_reservation(
    dispatcher_env, monkeypatch, event, change
):
    store, dispatcher, _, _, clock = dispatcher_env
    groups = {"1001", "1002"}
    async with queue_store.get_session() as db, db.begin():
        db.add_all([_live_target(room, *groups) for room in ("0777", "777")])
    handler = _FakeHandler(active_groups={"777": groups, "0777": groups})
    dispatcher.register_handler("live_monitor", handler)
    req = PushEnqueueRequest(
        "bilibili",
        "live_monitor",
        event,
        "777",
        "777:123",
        "live_recovery",
        [PlannedTarget("group", "1001")],
    )
    item_id = (await store.enqueue(req)).item_id
    other = replace(
        req,
        source_key="0777",
        event_id="0777:124" if change == "other_session" else "0777:123",
        event_type=("live_start" if event == "live_end" else "live_end")
        if change == "other_direction"
        else event,
        targets=[
            PlannedTarget(
                "group",
                "1002" if change == "other_member" else "1001",
                status="pending" if change == "pending" else "sent",
            )
        ],
    )
    read = store.get_claimed_target
    injected = False

    async def read_then_import(item_id, batch_id, target_id, attempt_id=None):
        nonlocal injected
        row = await read(item_id, batch_id, target_id, attempt_id)
        if not injected and attempt_id is not None and row is not None:
            injected = True
            async with queue_store.get_session() as db, db.begin() as tx:
                assert (await store.enqueue(other, session=db)).item_id
                if change == "rollback":
                    await tx.rollback()
        return row

    monkeypatch.setattr(store, "get_claimed_target", read_then_import)
    await clock.drive_until(
        dispatcher.release_items(
            [item_id], actor="admin", at_all=False, wait_for_completion=True
        )
    )
    assert injected
    await store.recover_interrupted_items()
    async with queue_store.get_session() as db:
        receipts = list(
            await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        )
    if change in ("confirmed", "pending"):
        # The first reservation became stale. A fresh one may be opened
        # before observing the conflict. Neither may reach the transport.
        assert receipts and set(receipts) == {"not_sent"}
    elif change == "rollback":
        assert receipts == ["not_sent", "confirmed"]
    else:
        assert receipts == ["confirmed"]
