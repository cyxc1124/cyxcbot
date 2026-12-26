"""The same durable evidence must survive settlement retries and process loss."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _isolated_push_db
from test_push_recovery_contract import _take

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDeliveryRecord,
    PushPlanTarget,
    PushTargetClock,
)
from shared.push import PushQueueStore, ensure_utc
from shared.push.dispatcher import _ActiveBatchState
from shared.push.execution import BatchExecution
from shared.push.outbox import executing
from shared.push.settlement import record_stop
from shared.push.settlement_rules import STOP_REASONS

isolated_push_db = _isolated_push_db


async def _approve(session, store, item):
    async with session() as db, db.begin():
        batch = PushBatch(total_items=1)
        db.add(batch)
        await db.flush()
        accepted, _ = await store.claim_for_release(
            [item], batch_id=batch.id, session=db, allow_uncertain=True
        )
        assert accepted == [item]
        bid = batch.id
    return await _take(session, bid)


async def _submit(store, item, owner, target, result, *, error=None):
    bid = owner.batch_id
    epoch = (await store.plan_epochs(bid))[target.id]
    with executing(owner):
        attempt = await store.reserve_part(bid, target.id, 0, epoch)
        assert attempt
        if result == "unknown":
            await store.mark_target_outcome(
                item,
                "group",
                target.target_id,
                batch_id=bid,
                attempt_id=attempt,
                status="uncertain",
            )
        else:
            await store.update_target_progress(
                item,
                "group",
                target.target_id,
                batch_id=bid,
                attempt_id=attempt,
                part_progress=int(result == "confirmed"),
                receipt=result,
                total_parts=1,
            )
            if error:
                await store.mark_target_outcome(
                    item,
                    "group",
                    target.target_id,
                    batch_id=bid,
                    status="failed",
                    error=error,
                )


async def _finish(session, store, item, owner, mode, monkeypatch):
    bid = owner.batch_id
    if mode != "restart":
        execution = BatchExecution(
            SimpleNamespace(session=session, store=store),
            _ActiveBatchState(bid, asyncio.Event(), {}, claim=owner),
            [item],
            "admin",
            False,
            15,
        )
        with executing(owner):
            if mode == "audit_failure":
                writes = []

                async def blocked(entry, **kwargs):
                    writes.append(entry.queue_item_id)
                    raise RuntimeError("audit unavailable")

                with monkeypatch.context() as m:
                    m.setattr(store, "record_delivery", blocked)
                    await execution.finish()
                assert writes == [item] * 3
                assert execution.deferred == {item}
            elif mode == "lost_reply":
                first = await execution._settle_item(item, False)
                assert first and await execution._settle_item(item, False) == first
            else:
                await execution.finish()
                assert execution.finished.keys() == {item}
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        records = (
            await db.scalars(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.batch_id == bid,
                    PushDeliveryRecord.action == "release",
                )
            )
        ).all()
        assert len(records) == 1
        assert records[0].execution_key == f"{bid}:{item}"
        return batch, records[0]


@pytest.mark.parametrize("mode", ["finish", "restart", "audit_failure", "lost_reply"])
@pytest.mark.parametrize(
    "stop", ["source_expired", "unverifiable", "channel_lost", "aborted", "interrupted"]
)
async def test_retry_counts_only_the_current_body_receipt(
    isolated_push_db, monkeypatch, mode, stop
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("retry", "1001", "1002", "1003"))).item_id
    old = await _approve(session, store, item)
    targets = (await store.get_item(item)).targets
    await _submit(store, item, old, targets[0], "unknown")
    for t in targets[1:]:
        await _submit(store, item, old, t, "rejected", error="上批拒绝")
    await store.recover_interrupted_items()
    assert [t.status for t in (await store.get_item(item)).targets] == [
        "uncertain",
        "failed",
        "failed",
    ]

    owner = await _approve(session, store, item)
    bid = owner.batch_id
    await _submit(store, item, owner, targets[-1], "confirmed")
    if stop == "source_expired":
        with executing(owner):
            assert await store.expire_item(item, reason="已结束", batch_id=bid)
        row = await store.get_item(item)
        assert all(t.owner_batch_id is None for t in row.targets)
    else:
        async with session() as db, db.begin():
            if stop == "aborted":
                (await db.get(PushBatch, bid)).abort_requested = True
            await record_stop(db, bid, stop, item_id=item)
    batch, record = await _finish(session, store, item, owner, mode, monkeypatch)
    assert record.outcome == "partial"
    assert record.target_total == 3 and record.target_succeeded == 1
    assert record.target_failed == 0
    assert [
        (t["status"], t["error"], t["part_progress"])
        for t in json.loads(record.targets_json)
    ] == [
        ("pending", None, 0),
        ("pending", None, 0),
        ("sent", None, 1),
    ]
    assert record.reason == STOP_REASONS[stop]
    assert batch.aborted_items == int(
        stop in ("aborted", "interrupted", "channel_lost")
    )
    assert batch.failed_items == 1 - batch.aborted_items
    row = await store.get_item(item)
    assert [(t.status, t.last_error) for t in row.targets[1:]] == [
        ("failed", "上批拒绝"),
        ("sent", None),
    ]
    assert row.targets[0].status == "uncertain"
    async with session() as db:
        attempts = (
            await db.scalars(select(PushAttempt).where(PushAttempt.batch_id == bid))
        ).all()
        assert [(a.target_pk, a.status) for a in attempts] == [
            (targets[-1].id, "confirmed")
        ]
        if stop == "source_expired":
            expire = await db.scalar(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.action == "expire",
                    PushDeliveryRecord.batch_id == bid,
                )
            )
            assert expire.target_failed == 0 and expire.execution_key is None


@pytest.mark.parametrize("mode", ["finish", "restart", "audit_failure", "lost_reply"])
@pytest.mark.parametrize("result", ["not_sent", "rejected", "confirmed"])
async def test_imported_unknown_never_becomes_a_new_attempt(
    isolated_push_db, monkeypatch, mode, result
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("legacy", "1001"))).item_id
    await store.mark_target_outcome(
        item, "group", "1001", status="uncertain", error="旧系统记录"
    )
    owner = await _approve(session, store, item)
    target = (await store.get_item(item)).targets[0]
    await _submit(
        store,
        item,
        owner,
        target,
        result,
        error="平台再次明确拒绝" if result == "rejected" else None,
    )
    stopped_at = utcnow()
    async with session() as db, db.begin():
        await record_stop(
            db, owner.batch_id, "deadline", target_pk=target.id, now=stopped_at
        )
        await record_stop(db, owner.batch_id, "channel_lost")

    batch, record = await _finish(session, store, item, owner, mode, monkeypatch)
    row = await store.get_item(item)
    (snapshot,) = json.loads(record.targets_json)
    assert (
        snapshot["status"]
        == {"not_sent": "pending", "rejected": "failed", "confirmed": "sent"}[result]
    )
    assert snapshot["error"] == ("平台再次明确拒绝" if result == "rejected" else None)
    assert record.target_failed == int(result == "rejected")
    assert record.target_succeeded == int(result == "confirmed")
    assert STOP_REASONS["deadline"] in record.reason
    assert batch.failed_items == int(result != "confirmed")
    assert batch.completed_items == int(result == "confirmed")
    if result == "confirmed":
        assert row.targets[0].status == "sent"
    else:
        assert (
            row.targets[0].status == "uncertain"
            and row.targets[0].last_error == "旧系统记录"
        )
        assert not (await store.claim_for_release([item], batch_id=999))[0]
    async with session() as db:
        plan = await db.get(PushPlanTarget, (owner.batch_id, target.id))
        assert (
            plan.stop_reason == "deadline" and ensure_utc(plan.stopped_at) == stopped_at
        )
        rows = (
            await db.execute(
                select(PushAttempt.batch_id, PushAttempt.status).order_by(
                    PushAttempt.id
                )
            )
        ).all()
        assert rows == [(0, "legacy_unknown"), (owner.batch_id, result)]
        if result == "not_sent":
            assert await db.scalar(select(PushTargetClock)) is None
