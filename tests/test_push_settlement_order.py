"""Receipts can commit while an earlier decision still gates the final audit."""

import asyncio

import pytest
from push_platform_fixtures import (
    claim_request,
)
from push_platform_fixtures import (
    isolated_push_db as isolated_push_db,
)
from push_platform_fixtures import (
    platform_env as platform_env,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_collection import _online
from test_push_source_observation import _pin

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueTarget,
)
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    ReleaseValidationResult,
    TargetSendResult,
    ensure_utc,
)
from shared.push.after_commit import on_commit
from shared.push.execution import BatchExecution
from shared.push.settlement_rules import STOP_REASONS


def _signal_settlement(monkeypatch, expected):
    entering = asyncio.Event()
    settle = BatchExecution._settle_item

    async def before(self, item_id, aborted):
        if item_id == expected:
            entering.set()
        return await settle(self, item_id, aborted)

    monkeypatch.setattr(BatchExecution, "_settle_item", before)
    return entering


@pytest.mark.parametrize(
    "state", ["early", "waiting", "lost_reply", "rollback", "restart"]
)
@pytest.mark.parametrize("kind", ["confirmed", "unverifiable"])
async def test_receipt_waits_for_abort_decision_before_final_audit(
    platform_env, monkeypatch, state, kind
):
    d, h, _ = await _online(platform_env)
    i, j = [
        (await d.store.enqueue(claim_request(g, event_id=e))).item_id
        for g, e in [("10001", "201"), ("OPENID_B", "202")]
    ]
    sent = {k: asyncio.Event() for k in (i, j)}
    release = {k: asyncio.Event() for k in (i, j)}

    settling = _signal_settlement(monkeypatch, i)

    async def send(item, *args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        sent[item.id].set()
        await release[item.id].wait()
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    async def validate(item):
        if kind == "unverifiable" and item.id == i:
            sent[i].set()
            await release[i].wait()
            return ReleaseValidationResult("unverifiable", "来源暂时无法核实")
        return ReleaseValidationResult("valid")

    h.validation_fn = validate
    h.on_send = send
    if state == "restart":
        progress = BatchExecution._progress

        async def interrupt(self, status=None):
            if status:
                raise asyncio.CancelledError("crash before final count")
            return await progress(self, status)

        monkeypatch.setattr(BatchExecution, "_progress", interrupt)
    result = await d.release_items([i, j], interval_seconds=1, command_id="test-abort")
    bid = result.batch_id
    async with d.session() as db:
        dialect = db.get_bind().dialect
    execute = AsyncSession.execute
    commit = dialect.do_commit
    paused, resume = asyncio.Event(), asyncio.Event()

    async def stop_update(db, statement, *args, **kw):
        if (
            not paused.is_set()
            and statement.is_update
            and statement.table.name == PushDispatchJob.__tablename__
        ):
            paused.set()
            await resume.wait()
        return await execute(db, statement, *args, **kw)

    def inject(conn):
        if state == "rollback":
            dialect.do_rollback(conn)
            raise OSError("abort rollback")
        commit(conn)
        if state == "lost_reply":
            raise OSError("abort lost_reply")

    async def audit_row():
        async with d.session() as db:
            return await db.scalar(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.execution_key == f"{bid}:{i}"
                )
            )

    try:
        async with asyncio.timeout(8):
            await asyncio.gather(*(e.wait() for e in sent.values()))
            monkeypatch.setattr(AsyncSession, "execute", stop_update)
            before = utcnow()
            abort = asyncio.create_task(d.abort_batch(bid, wait_for_completion=False))
            await paused.wait()
            queued = utcnow()
            if state == "early":
                resume.set()
                await abort
            loss = utcnow() if kind == "confirmed" else None
            if kind == "confirmed":
                await d.channel_service.record_channel_disconnected(
                    CHANNEL_ONEBOT, still_connected=False, at=loss
                )
            release[i].set()
            await settling.wait()
            early_audit = await audit_row()
            if state != "early":
                assert early_audit is None
                current = await d.get_batch(bid)
                assert (
                    current.completed_items
                    + current.failed_items
                    + current.aborted_items
                    == 0
                )
                if kind == "confirmed":
                    async with d.session() as db:
                        assert list(
                            await db.scalars(
                                select(PushAttempt.status).where(
                                    PushAttempt.status == "confirmed"
                                )
                            )
                        ) == ["confirmed"]
            if state != "early":
                with monkeypatch.context() as patch:
                    patch.setattr(dialect, "do_commit", inject)
                    resume.set()
                    if state in ("waiting", "restart"):
                        assert (await abort).abort_requested
                    else:
                        with pytest.raises(OSError, match=state):
                            await abort
    finally:
        resume.set()
        for r in release.values():
            r.set()
        await asyncio.wait_for(d.wait_for_batch(bid), 5)
    if state == "restart":
        assert (await d.get_batch(bid)).status == "running"
        await d.store.recover_interrupted_items()
    await d.reconcile()
    for _ in range(2):
        assert await d.store.recover_interrupted_items() == (0, 0)
    batch = await d.get_batch(bid)
    audit = await audit_row()
    async with d.session() as db:
        p = await db.scalar(
            select(PushPlanTarget)
            .join(PushQueueTarget, PushQueueTarget.id == PushPlanTarget.target_pk)
            .where(PushQueueTarget.item_id == i)
        )
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"] * (
            2 if kind == "confirmed" else 1
        )
        assert len(list(await db.scalars(select(PushDeliveryRecord)))) == 2
    assert batch.abort_requested == (state != "rollback")
    if kind == "confirmed":
        assert batch.completed_items == 2 and audit.outcome == "success"
    else:
        assert batch.completed_items == 1
    if state != "rollback":
        assert (
            p.stop_reason == "aborted" and before <= ensure_utc(p.stopped_at) <= queued
        )
    else:
        assert p.stop_reason == (
            "channel_lost" if kind == "confirmed" else "unverifiable"
        )
    if kind == "unverifiable" and state != "rollback":
        assert (audit.outcome, batch.aborted_items, batch.failed_items) == (
            "aborted",
            1,
            0,
        )
    assert audit.reason == STOP_REASONS[p.stop_reason]


@pytest.mark.parametrize("later", ["none", "disconnect", "abort"])
@pytest.mark.parametrize("mode", ["not_sent", "confirmed", "rejected", "unknown"])
@pytest.mark.parametrize("slow", [True, False])
async def test_expire_before_sibling_done(platform_env, monkeypatch, later, mode, slow):
    d, h, _ = await _online(platform_env)
    first, other = await _pin(d, "10001"), await _pin(d, "OPENID_B")
    assert first and other and first != other
    ready, queued, resume, confirmed, go, final = [asyncio.Event() for _ in range(6)]
    expire = d.store.expire_item
    writes = []

    async def validate(item):
        if item.id == first:
            await ready.wait()
            return ReleaseValidationResult("expired", "旧置顶已取消")
        return ReleaseValidationResult("valid")

    async def pause(*args, **kwargs):
        queued.set()
        if slow:
            await resume.wait()
        on_commit(kwargs["session"], confirmed.set)
        writes.append(await expire(*args, **kwargs))
        return writes[-1]

    calls = []
    settling = _signal_settlement(monkeypatch, other)

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        assert item.id == other
        assert await can_send.before_part()
        if mode != "not_sent":
            calls.append(can_send.take_permit())
        ready.set()
        await go.wait()
        if mode == "not_sent":
            calls.append(can_send.take_permit())
            return TargetSendResult(False, actually_attempted=False)
        if mode == "rejected":
            can_send.remember_terminal_rejection("明确拒绝")
            await can_send.not_sent(attempted=True)
            return TargetSendResult(False, terminal_rejected=True)
        if mode == "unknown":
            return TargetSendResult(False, error="no response")
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    rec = d.store.record_delivery

    async def record(entry, **kwargs):
        if entry.action == "release":
            on_commit(kwargs["session"], final.set)
        return await rec(entry, **kwargs)

    monkeypatch.setattr(d.store, "expire_item", pause)
    monkeypatch.setattr(d.store, "record_delivery", record)
    h.validation_fn = validate
    h.on_send = send
    batch = await d.release_items([first, other], interval_seconds=1)
    try:
        async with asyncio.timeout(5):
            await queued.wait()
            if not slow:
                await confirmed.wait()
            if later == "disconnect":
                await d.channel_service.record_channel_disconnected(
                    CHANNEL_OFFICIAL_QQ, still_connected=False
                )
            elif later == "abort":
                await d.abort_batch(batch.batch_id, wait_for_completion=False)
            go.set()
            if slow:
                await settling.wait()
                assert not final.is_set()
                async with d.session() as db:
                    assert list(await db.scalars(select(PushAttempt.status))) == [mode]
                    assert not await db.scalar(
                        select(PushDeliveryRecord).where(
                            PushDeliveryRecord.action == "release"
                        )
                    )
    finally:
        go.set()
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(batch.batch_id), 6)
    assert confirmed.is_set() and writes == [True]
    assert calls == [mode != "not_sent"]
    sibling = await d.store.get_item(other)
    batch = await d.get_batch(batch.batch_id)
    async with d.session() as db:
        plans = list(
            await db.scalars(select(PushPlanTarget).order_by(PushPlanTarget.target_pk))
        )
        attempts = list(await db.scalars(select(PushAttempt.status)))
        records = (
            await db.execute(
                select(
                    PushDeliveryRecord.action,
                    PushDeliveryRecord.outcome,
                    PushDeliveryRecord.reason,
                )
            )
        ).all()
        assert attempts == [mode]
        assert sibling.status == "expired" or (
            mode in ("confirmed", "rejected") and sibling.status == "completed"
        )
        assert plans[1].stop_reason == "source_expired"

        assert plans[0].stop_reason == "source_expired"
        assert batch.completed_items == int(mode == "confirmed")
        assert batch.completed_items + batch.aborted_items + batch.failed_items == 2
        executions = [r for r in records if r.action == "release"]
        assert len(executions) == int(mode != "not_sent")
        if executions:
            assert STOP_REASONS["source_expired"] in executions[0].reason
        if later == "disconnect" and mode == "not_sent":
            assert batch.aborted_items == 0 and batch.failed_items == 2


async def test_later_abort_does_not_reclassify_unaudited_expiry(
    platform_env, monkeypatch
):
    dispatcher, handler, _ = await _online(platform_env)
    first, other = await _pin(dispatcher, "10001"), await _pin(dispatcher, "OPENID_B")
    sent, release = asyncio.Event(), asyncio.Event()

    async def validate(item):
        if item.id == first:
            await sent.wait()
            return ReleaseValidationResult("expired", "来源已失效")
        return ReleaseValidationResult("valid")

    async def send(item, *args, can_send, on_part_sent, **kwargs):
        assert (
            item.id == other and await can_send.before_part() and can_send.take_permit()
        )
        sent.set()
        await release.wait()
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    progress = BatchExecution._progress

    async def interrupt(self, status=None):
        if status:
            raise asyncio.CancelledError
        return await progress(self, status)

    monkeypatch.setattr(BatchExecution, "_progress", interrupt)
    handler.validation_fn, handler.on_send = validate, send
    bid = (await dispatcher.release_items([first, other], interval_seconds=1)).batch_id
    try:
        async with asyncio.timeout(6):
            await sent.wait()
            while (await dispatcher.get_batch(bid)).failed_items != 1:
                await asyncio.sleep(0.005)
            assert (
                await dispatcher.abort_batch(bid, wait_for_completion=False)
            ).abort_requested
    finally:
        release.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 6)
    assert (await dispatcher.get_batch(bid)).status == "running"
    for _ in range(2):
        await dispatcher.store.recover_interrupted_items()
        batch = await dispatcher.get_batch(bid)
        assert (batch.completed_items, batch.aborted_items, batch.failed_items) == (
            1,
            0,
            1,
        )
