"""Late evidence, standalone confirmations and the caller's transaction."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_legacy_time import plugin as plugin
from test_push_maintenance import claim, request
from test_push_roster import A, B, legacy_requests

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, PushQueueItem
from shared.notify.x_delivery import COMPLETED_TARGET, REJECTED_TARGET
from shared.push import build_request_from_legacy_x_pending
from shared.push.subscriptions import pending_members, update_subscriptions


@pytest.mark.parametrize("kind", ["dynamic", "video", "tweet", "live_start", "pinned"])
@pytest.mark.parametrize("approved", [False, True])
async def test_publication_after_collection(dispatcher_env, kind, approved):
    store, dispatcher, *_ = dispatcher_env
    make = await legacy_requests(dispatcher.session, kind)
    event = replace(
        make(B, "body"),
        observed_at=utcnow(),
        event_time=None,
        event_time_reliable=False,
    )
    pk = (await store.enqueue(event, reopen_terminal=kind == "pinned")).item_id
    if approved:
        await claim(dispatcher.session, store, [pk])
    # Another channel supplies the time but does not include B in its delivery.
    proof = replace(
        make(A, "body"),
        event_time=utcnow() - timedelta(days=1),
        event_time_reliable=True,
    )
    await store.enqueue(proof)
    await store.enqueue(event)
    saved = await store.get_item(pk)
    member = next(t for t in saved.targets if t.target_id == B)
    assert member.status == ("pending" if kind == "pinned" else "unsubscribed")


@pytest.mark.parametrize("receipt", [COMPLETED_TARGET, REJECTED_TARGET])
@pytest.mark.parametrize("reliable", [False, True])
async def test_existing_tweet_respects_identifiable_roster(
    dispatcher_env, receipt, reliable
):
    store, dispatcher, *_ = dispatcher_env
    make = await legacy_requests(dispatcher.session, "tweet")
    event = replace(
        make(B, "body"),
        imported_pending=False,
        enqueue_reason="offline_backlog",
        payload={
            "snapshot_kind": "x_tweet",
            "tweet_id": "201",
            "username": "100",
            "text": "body",
        },
    )
    pk = (await store.enqueue(event)).item_id
    proof = build_request_from_legacy_x_pending(
        "100",
        tweet_id="201",
        fingerprint="roster:",
        group_entries=[("00" + B, receipt)],
        user_entries=[],
        event_time=utcnow(),
        event_time_reliable=reliable,
    )
    await store.enqueue(proof)
    target = (await store.get_item(pk)).targets[0]
    assert target.status == ("uncertain" if reliable else "pending")
    assert target.sent_at is None


async def test_reconfirm_new_uncertain_member(dispatcher_env):
    store, dispatcher, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {A, B}})
    dispatcher.register_handler("dynamic_monitor", handler)
    event = request("803", A, B)
    event.targets[0] = replace(event.targets[0], status="uncertain")
    pk = (await store.enqueue(event)).item_id
    first = await store.get_item(pk)
    await store.mark_target_outcome(pk, "group", B, status="uncertain", error="unknown")
    current = await store.get_item(pk)
    assert current.version > first.version
    assert all(t.status == "uncertain" for t in current.targets)
    result = await dispatcher.release_items(
        [pk],
        expected_versions={pk: first.version},
        command_id="confirm-first",
        allow_uncertain=True,
        wait_for_completion=True,
    )
    assert not result.accepted_ids and not handler.sent_log


@pytest.mark.parametrize("prior", ["empty", "read", "write"])
@pytest.mark.parametrize("rollback", ["outer", "inner", "none"])
async def test_cursor_savepoint(dispatcher_env, prior, rollback):
    store, dispatcher, *_ = dispatcher_env
    async with dispatcher.session() as db, db.begin() as outer:
        if prior == "read":
            await db.scalar(select(DynamicMonitorState.last_dynamic_id))
        if prior == "write":
            await db.execute(
                update(DynamicMonitorState).where(False).values(last_dynamic_id=0)
            )
        async with db.begin_nested() as nested:
            await store.enqueue(request("501", A), session=db)
            if rollback == "inner":
                await nested.rollback()
        db.add(DynamicMonitorState(uid="100", last_dynamic_id=501))
        await db.flush()
        if rollback == "outer":
            await outer.rollback()
    async with dispatcher.session() as check:
        assert bool(await check.scalar(select(PushQueueItem))) == (rollback == "none")
        assert bool(await check.scalar(select(DynamicMonitorState))) == (
            rollback != "outer"
        )


@pytest.mark.parametrize("direction", ["start", "end"])
def test_restore_before_render_uses_saved_capture(plugin, direction):
    delivery = plugin("live_monitor", "notification_delivery")
    states = plugin("live_monitor", "state_store")
    state = delivery.LiveRoomState(room_id=100)
    prefix = f"pending_{direction}"
    data = {
        prefix: True,
        prefix + "_groups": ["001001", "1001"],
        prefix + "_users": ["001001"],
        prefix + "_observed_at": utcnow().timestamp(),
    }
    states._restore_pending(state, direction, data, None, set())
    assert getattr(state, prefix + "_observed_at") == data[prefix + "_observed_at"]
    assert (
        getattr(state, prefix + "_groups")
        == getattr(state, prefix + "_users")
        == ["1001"]
    )
    getattr(state, f"clear_{prefix}")()
    assert getattr(state, prefix + "_observed_at") is None


def test_historical_addresses_keep_recipient_type():
    assert pending_members(None, ["001001", "1001"], ["001001"], observed_at=None) == (
        ["1001"],
        ["1001"],
    )


async def test_live_alias_supplies_earlier_start(dispatcher_env):
    store, dispatcher, *_ = dispatcher_env
    make = await legacy_requests(dispatcher.session, "live_start")
    event = replace(
        make(B, "body"),
        observed_at=utcnow(),
        event_time=None,
        event_time_reliable=False,
    )
    pk = (await store.enqueue(event)).item_id
    async with dispatcher.session() as db, db.begin():
        await update_subscriptions(
            db, "live_monitor", "0100", {("group", B)}, fresh=True
        )
    proof = replace(
        event,
        source_key="0100",
        event_id="0100:201",
        subscription_scope=None,
        event_time=utcnow() - timedelta(days=1),
        event_time_reliable=True,
    )
    await store.enqueue(proof)
    assert (await store.get_item(pk)).targets[0].status == "unsubscribed"
