"""One pin round can have multiple independent bodies and receipt histories."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_maintenance import request
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import start

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, PushQueueItem
from shared.push import PushQueueStore
from shared.push.outbox import executing
from shared.push.pin_origins import pin_origins_with_receipts

A, B = "10001", "10002"
GROUPS = (A, B)


def _pin(group, *, number=1):
    return replace(
        request("201", group, event_type="pinned"),
        subscription_scope={f"group:{g}": "" for g in GROUPS},
        pin_round=number,
        payload={"body": group, "previous_pinned_id": 101},
    )


def _baselines(delivered=()):
    return {f"group:{g}": ["", 201 if g in delivered else 101] for g in GROUPS}


async def _stage(session, store, anchor, origins):
    items = [
        (await store.enqueue(_pin(g), reopen_terminal=g == A)).item_id for g in GROUPS
    ]
    assert items[0] != items[1]
    async with session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100",
                pinned_dynamic_id=201,
                pinned_queue_item_id=items[anchor] if anchor is not None else None,
                pin_origins=origins,
            )
        )
    return items


@pytest.mark.parametrize("anchor", [0, 1, None])
@pytest.mark.parametrize("remove_first", [0, 1])
@pytest.mark.parametrize("delivered", [GROUPS, (B,), ()])
async def test_pin_baselines_are_independent_of_pointer_and_cleanup_order(
    isolated_push_db, anchor, remove_first, delivered
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    items = await _stage(session, store, anchor, _baselines())
    for group in delivered:
        await store.mark_target_outcome(
            items[GROUPS.index(group)], "group", group, status="sent"
        )
    await store.expire_by_source("dynamic_monitor", "100", ["pinned"], reason="unpin")
    expected = _baselines(delivered)
    first, remaining = items[remove_first], items[1 - remove_first]
    async with session() as db, db.begin():
        state = await db.get(DynamicMonitorState, "100")
        for item_id, group in zip(items, GROUPS, strict=True):
            row = await store.get_item(item_id, session=db)
            assert [target.target_id for target in row.targets] == [group]
            assert pin_origins_with_receipts(state, row) == expected
        (await db.get(PushQueueItem, first)).resolved_at = utcnow() - timedelta(days=31)
    assert (await store.cleanup_terminal_items())[0] == 1
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pinned_queue_item_id == (None if anchor is None else remaining)
        assert state.pin_origins == expected
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    await PushQueueStore().recover_interrupted_items()
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pinned_queue_item_id is None
        assert state.pin_origins == expected


@pytest.mark.parametrize("origins", [None, {}])
async def test_legacy_and_empty_pin_baselines_remain_distinct(
    isolated_push_db, origins
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first, second = await _stage(session, store, 0, origins)
    await store.expire_item(first, reason="unpin")
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pin_origins == (_baselines() if origins is None else {})


async def test_cleanup_never_persists_a_sibling_reservation(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first, second = await _stage(session, store, 0, _baselines())
    await store.ignore_items([first])
    worker, tid, epoch = await start(session, store, second)
    with executing(worker):
        bid = worker.batch_id
        attempt = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert attempt
        async with session() as db:
            state = await db.get(DynamicMonitorState, "100")
            row = await store.get_item(first, session=db)
            assert pin_origins_with_receipts(state, row) == _baselines((B,))
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
        async with session() as db:
            state = await db.get(DynamicMonitorState, "100")
            assert state.pin_origins == _baselines()
            assert state.pinned_queue_item_id == second
        await store.mark_target_outcome(
            second, "group", B, status="uncertain", batch_id=bid, attempt_id=attempt
        )
        await store.finalize_item_after_attempt(second, batch_id=bid, aborted=True)
    await store.ignore_items([second])
    # The worker has only finished the item. Keep its plan until batch settlement.
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 0
    await store.recover_interrupted_items()
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    async with session() as db:
        assert (await db.get(DynamicMonitorState, "100")).pin_origins == _baselines(
            (B,)
        )


async def test_previous_round_cannot_rewrite_new_receipts(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first, second = await _stage(session, store, 0, _baselines())
    await store.mark_target_outcome(second, "group", B, status="sent")
    await store.expire_item(first, reason="unpin")
    fresh = await store.enqueue(_pin(A, number=2), reopen_terminal=True)
    async with session() as db, db.begin():
        state = await db.get(DynamicMonitorState, "100")
        state.pinned_queue_item_id = fresh.item_id
        for pk in (first, second, fresh.item_id):
            assert (
                pin_origins_with_receipts(state, await store.get_item(pk, session=db))
                == _baselines()
            )
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pinned_queue_item_id == fresh.item_id
        assert state.pin_origins == _baselines()


@pytest.mark.parametrize("rejoined", [True, False])
async def test_ignore_uncertain_sibling_only_affects_same_subscription(
    isolated_push_db, rejoined
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    baseline = _baselines()
    if rejoined:
        baseline["group:" + B] = ["new", 301]
    first, second = await _stage(session, store, 0, baseline)
    await store.mark_target_outcome(second, "group", B, status="uncertain")
    assert (await store.ignore_items([second]))[0] == [second]
    expected = baseline if rejoined else _baselines((B,))
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pinned_queue_item_id == first
        assert state.pin_origins == expected
    await store.expire_item(first, reason="unpin")
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2
    async with session() as db:
        assert (await db.get(DynamicMonitorState, "100")).pin_origins == expected
