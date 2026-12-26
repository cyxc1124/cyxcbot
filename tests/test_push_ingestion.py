"""Original recipients, observations and delivery evidence survive repeated collection."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_maintenance import claim, request
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, PushQueueItem
from shared.notify.x_delivery import CONFIRMED_TARGET
from shared.push import (
    PlannedTarget,
    PushQueueStore,
    build_request_from_legacy_live_entry,
    build_request_from_legacy_x_pending,
    decisions,
)
from shared.push.subscriptions import update_subscriptions

isolated_push_db = _isolated_push_db


def segments(text):
    return [{"type": "text", "data": {"text": text}}]


def legacy(text, *groups, at_all=False):
    return build_request_from_legacy_live_entry(
        "777",
        "start",
        {
            "message": segments(text),
            "groups": list(groups),
            "users": [],
            "at_all": at_all,
        },
        session_id="777:123",
    )


@pytest.mark.parametrize("text, at_all", [("B", False), ("A", True)])
async def test_different_body_cannot_move_original_recipients(
    isolated_push_db, text, at_all
):
    store = PushQueueStore()
    original = await store.enqueue(legacy("A", "1001"))
    changed = legacy(text, "1001", "1002", at_all=at_all)
    changed.targets[0] = PlannedTarget("group", "1001", status="sent", part_progress=1)
    changed.media_status = "available"
    second = await store.enqueue(changed)
    assert second.action == "merged" and second.added_targets == 1
    assert second.item_id != original.item_id
    repeated = await PushQueueStore().enqueue(changed)
    assert repeated.item_id == second.item_id and not repeated.added_targets
    assert await store.count_pending() == 2
    for out, body, group, prefix in (
        (original, "A", "1001", False),
        (second, text, "1002", at_all),
    ):
        item = await store.get_item(out.item_id)
        assert item.at_all_configured is prefix
        assert [(t.target_id, t.status, t.part_progress) for t in item.targets] == [
            (group, "pending", 0)
        ]
        assert json.loads(item.payload_json)["segments"] == segments(body)
        assert item.version == 1


async def test_concurrent_old_key_and_cross_channel_replay(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    base = legacy("A", "1001")
    out = await store.enqueue(base)
    async with session() as db, db.begin():
        item = await db.get(PushQueueItem, out.item_id)
        item.dedupe_key = "legacy-key"
    other = legacy("A", "OPENID_B")
    other.payload["snapshot_created_at"] = 999
    results = await asyncio.gather(
        *(
            store.enqueue(plan)
            for plan in (other, other, legacy("B", "1002"), legacy("B", "1002"))
        )
    )
    assert {x.item_id for x in results[:2]} == {out.item_id}
    assert results[2].item_id == results[3].item_id != out.item_id
    assert sum(x.added_targets for x in results) == 2
    first = await store.get_item(out.item_id)
    assert [t.channel for t in first.targets] == ["onebot", "official_qq"]
    assert await store.count_pending() == 2


async def test_deferred_capture_freezes_once_and_does_not_adopt_another_body(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    initial = request("dynamic-1", "1001")
    initial.payload = {"snapshot_kind": "dynamic_item", "dynamic": {"content": "A"}}
    initial.media_status = "deferred"
    row = await store.enqueue(initial)
    batch, _ = await claim(session, store, [row.item_id])
    assert not await store.update_item_payload_segments(row.item_id, segments("wrong"))
    assert await store.update_item_payload_segments(
        row.item_id, segments("A"), batch_id=batch, snapshot_kind="rendered_message"
    )
    assert not await store.update_item_payload_segments(
        row.item_id, segments("B"), batch_id=batch
    )
    late = replace(initial, targets=[PlannedTarget("user", "OPENID_B")])
    assert (await store.enqueue(late)).item_id == row.item_id
    altered = replace(
        initial,
        targets=[PlannedTarget("group", "1002")],
        payload={"segments": segments("B")},
        media_status="available",
    )
    second = await store.enqueue(altered)
    assert second.item_id != row.item_id
    item = await store.get_item(row.item_id)
    assert json.loads(item.payload_json)["segments"] == segments("A")
    assert [(t.target_id, t.owner_batch_id) for t in item.targets] == [
        ("1001", batch),
        ("OPENID_B", None),
    ]


async def test_approved_plan_stays_immutable_after_owner_release(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    out = await store.enqueue(request("progress", "1001"))
    batch, _ = await claim(session, store, [out.item_id])
    await store.finalize_item_after_attempt(out.item_id, batch_id=batch, aborted=True)
    before = await store.get_item(out.item_id)
    assert before.targets[0].owner_batch_id is None
    retry = request("progress", "1001")
    retry.targets = [
        PlannedTarget(
            "group",
            "1001",
            status="sent",
            plan_fingerprint="changed",
            part_progress=2,
            total_parts=2,
        )
    ]
    await store.enqueue(retry)
    after = await store.get_item(out.item_id)
    assert after.version == before.version
    assert after.targets[0].status == before.targets[0].status
    assert not after.targets[0].part_progress
    assert not after.targets[0].plan_fingerprint


async def test_split_keeps_original_cutoff_and_rolls_back_with_caller(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first = legacy("A", "1001")
    first.observed_at = utcnow() - timedelta(hours=1)
    await store.enqueue(first)
    async with session() as db, db.begin():
        await update_subscriptions(
            db,
            "live_monitor",
            "777",
            {("group", "1001"), ("group", "1002"), ("group", "1003")},
            previous={("group", "1001"), ("group", "1002")},
        )
    alternate = legacy("B", "1002", "1003")
    async with session() as db:
        out = await store.enqueue(alternate, session=db)
        assert out.added_targets == 1
        await db.rollback()
    assert await store.count_pending() == 1
    out = await store.enqueue(alternate)
    assert [t.target_id for t in (await store.get_item(out.item_id)).targets] == [
        "1002"
    ]


async def test_live_session_prefix_alias_never_duplicates_the_receiver(
    isolated_push_db,
):
    store = PushQueueStore()
    original = legacy("A", "1001")
    first = await store.enqueue(replace(original, event_id="0777:123"))
    replay = await store.enqueue(original)
    assert replay.item_id == first.item_id and replay.added_targets == 0
    assert await store.count_pending() == 1


async def test_missing_legacy_body_cannot_be_replaced_by_new_rendering(
    isolated_push_db,
):
    store = PushQueueStore()
    plan = legacy("A", "1001")
    plan.payload.update(segments=[], missing_legacy_body=True)
    first = await store.enqueue(plan)
    assert not await store.update_item_payload_segments(first.item_id, segments("B"))
    assert (
        json.loads((await store.get_item(first.item_id)).payload_json) == plan.payload
    )


@pytest.mark.parametrize("cleanup", [False, True])
async def test_completed_receives_late_channel_receipts_without_reopening(
    isolated_push_db, cleanup
):
    store = PushQueueStore()
    plan = legacy("A", "1001")
    first = await store.enqueue(plan)
    await store.mark_target_outcome(first.item_id, "group", "1001", status="sent")
    await store.finalize_item_after_attempt(first.item_id)
    done = await store.get_item(first.item_id)
    receipt = PlannedTarget(
        "group",
        "OPENID_B",
        status="sent",
        part_progress=2,
        total_parts=2,
        plan_fingerprint="original",
        sent_at=utcnow(),
    )
    replay = replace(plan, targets=[receipt])
    second = await store.enqueue(replay)
    assert second.action == "already_completed" and second.added_targets == 1
    assert not (await store.enqueue(replay)).added_targets
    updated = await store.get_item(first.item_id)
    assert updated.status == done.status == "completed"
    assert (
        updated.resolved_at == done.resolved_at and updated.version == done.version + 1
    )
    assert [
        (t.target_id, t.status, t.part_progress, t.plan_fingerprint)
        for t in updated.targets
    ] == [("1001", "sent", 0, ""), ("OPENID_B", "sent", 2, "original")]
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    late = await store.enqueue(legacy("A", "OPENID_B"))
    assert late.action == "already_completed"
    assert not await store.count_pending()


@pytest.mark.parametrize("alias", ["0777", "777"])
async def test_live_room_alias_shares_first_cutoff_but_not_the_original_snapshot(
    isolated_push_db, alias
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    initial = replace(
        request("0777:123", "1001", event_type="live_end"),
        source_key="0777",
        observed_at=utcnow() - timedelta(hours=1),
        event_time_reliable=False,
        payload={"segments": segments("A")},
    )
    first = await store.enqueue(initial)
    async with session() as db, db.begin():
        for source in ("0777", "777"):
            await update_subscriptions(
                db,
                "live_monitor",
                source,
                {("group", "1001"), ("group", "1002"), ("group", "1003")},
                previous={("group", "1001"), ("group", "1003")},
            )
    retry = replace(
        initial,
        source_key=alias,
        event_id="777:123",
        observed_at=utcnow(),
        targets=[PlannedTarget("group", "1002")],
        payload={"segments": segments("B")},
    )
    assert (await store.enqueue(retry)).action == "skipped"
    mixed = await store.enqueue(
        replace(retry, targets=[*retry.targets, PlannedTarget("group", "1003")])
    )
    assert mixed.action == "merged" and mixed.added_targets == 1
    assert mixed.item_id != first.item_id
    saved = await store.get_item(mixed.item_id)
    assert saved.source_key == alias
    assert json.loads(saved.payload_json)["segments"] == segments("B")
    assert [t.target_id for t in saved.targets] == ["1003"]
    assert (await store.enqueue(replace(retry, event_id="777:124"))).action == "created"


@pytest.mark.parametrize("reverse", [False, True])
async def test_legacy_x_aliases_keep_receipt_and_highest_compatible_offset(
    isolated_push_db, reverse
):
    store = PushQueueStore()
    groups = [("01001", 0), ("1001", CONFIRMED_TARGET)]
    users = [("01001", 1), ("1001", 3)]
    if reverse:
        groups.reverse()
        users.reverse()
    plan = build_request_from_legacy_x_pending(
        "name",
        tweet_id="123",
        fingerprint="fp",
        group_entries=groups,
        user_entries=users,
    )
    out = await store.enqueue(plan)
    row = await store.get_item(out.item_id)
    assert [
        (t.target_type, t.target_id, t.status, t.part_progress) for t in row.targets
    ] == [("group", "1001", "sent", 0), ("user", "1001", "pending", 3)]
    assert not (await store.enqueue(plan)).added_targets


@pytest.mark.parametrize("kind", ["dynamic", "pinned", "video"])
async def test_receipt_after_retirement_is_not_replayed(isolated_push_db, kind):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    original = replace(
        request("202", "1001", event_type=kind),
        subscription_scope={"group:1001": "", "group:1002": ""},
    )
    first = await store.enqueue(original)
    async with factory() as db, db.begin():
        await store.revoke_removed(db, "dynamic_monitor", "100", {("group", "1002")})
    assert (await store.get_item(first.item_id)).recipients_retired
    receipt = replace(original, targets=[PlannedTarget("group", "1002", status="sent")])
    assert (await store.enqueue(receipt)).added_targets == 1
    retry = replace(receipt, targets=[PlannedTarget("group", "1002")])
    assert (await store.enqueue(retry)).action == "already_completed"
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    assert (await store.enqueue(retry)).action == "already_completed"
    assert not await store.count_pending()


@pytest.mark.parametrize("status", ["pending", "sent"])
async def test_sqlite_cleanup_rechecks_receipts_before_detaching_pin(
    isolated_push_db, monkeypatch, status
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = replace(
        request("202", "1001", event_type="pinned"),
        subscription_scope={"group:1001": "", "group:1002": ""},
    )
    first = await store.enqueue(plan)
    async with factory() as db, db.begin():
        if db.get_bind().dialect.name != "sqlite":
            pytest.skip("PostgreSQL locks the snapshot before cleanup reads targets")
        db.add(
            DynamicMonitorState(
                uid="100",
                pinned_dynamic_id=202,
                pinned_queue_item_id=first.item_id,
                pin_origins={"group:1001": ["", 101], "group:1002": ["", 101]},
            )
        )
    await store.mark_target_outcome(first.item_id, "group", "1001", status="sent")
    await store.finalize_item_after_attempt(first.item_id)
    late = replace(plan, targets=[PlannedTarget("group", "1002", status=status)])
    write = decisions._write_decisions
    merged = False

    async def interleave(db, entries):
        nonlocal merged
        if not merged:
            merged = True
            assert (await PushQueueStore().enqueue(late)).added_targets == 1
        await write(db, entries)

    monkeypatch.setattr(decisions, "_write_decisions", interleave)
    deleted, _ = await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    assert merged and deleted == int(status == "sent")
    async with factory() as db:
        state = await db.get(DynamicMonitorState, "100")
        if status == "pending":
            assert state.pinned_queue_item_id == first.item_id
            assert (await store.get_item(first.item_id, session=db)).status == "pending"
        else:
            assert state.pinned_queue_item_id is None
            assert state.pin_origins["group:1002"] == ["", 202]
            assert (await decisions.read_decisions(db, plan))[0]["group:1002"] == "sent"
