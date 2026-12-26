"""Command decisions use the first committed policy read and accepted abort time."""

import asyncio
from contextlib import contextmanager

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.util import await_only
from test_push_collection import _online, _stage
from test_push_maintenance import claim
from test_push_policy_activation import _approved

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDeliveryRecord,
    PushPlanTarget,
    PushQueueTarget,
)
from shared.push import CHANNEL_ONEBOT, TargetSendResult, ensure_utc, outbox
from shared.push.approvals import IntervalConflict
from shared.push.policy import TIMEOUT_KEY


@pytest.mark.parametrize("command_id", [None, "review"])
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_interval_conflict_observes_commit_even_if_command_rolls_back(
    platform_env, monkeypatch, command_id, lost_reply
):
    d, _, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    async with d.session() as db:
        dialect = db.get_bind().dialect
    commit = dialect.do_commit
    committed, resume = asyncio.Event(), asyncio.Event()

    def delay_reply(connection):
        commit(connection)
        if not committed.is_set():
            committed.set()
            await_only(resume.wait())
            if lost_reply:
                raise OSError("policy reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(dialect, "do_commit", delay_reply)
        save = asyncio.create_task(
            cfg.set_settings({TIMEOUT_KEY: "1", "push_target_interval_seconds": "43"})
        )
        try:
            await asyncio.wait_for(committed.wait(), 5)
            before = utcnow()
            for _ in range(2):
                with pytest.raises(IntervalConflict, match="43 秒"):
                    await d.release_items(
                        [plan.item_id],
                        command_id=command_id,
                        expected_interval_seconds=15,
                    )
            observed = cfg.pending_push_activation.at
            assert observed and before <= observed <= utcnow()
            await d.channel_service.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
        finally:
            resume.set()
            if lost_reply:
                with pytest.raises(OSError, match="policy reply lost"):
                    await save
            else:
                await save
    await d.reconcile()
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        assert (member.stop_reason, ensure_utc(member.stopped_at)) == (
            "deadline",
            observed,
        )
        assert not await db.scalar(select(PushAttempt))


@contextmanager
def _rollback_abort(dialect):
    def reject_commit(connection):
        dialect.do_rollback(connection)
        raise OSError("abort rolled back")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dialect, "do_commit", reject_commit)
        with pytest.raises(OSError, match="abort rolled back"):
            yield


@pytest.mark.parametrize("rollback", [False, True])
async def test_abort_waiting_for_expiry_is_atomic_with_the_batch(
    platform_env, monkeypatch, rollback
):
    d, _, _ = await _online(platform_env)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, context, claim_request("10001"))
    queued, resume = asyncio.Event(), asyncio.Event()
    execute = AsyncSession.execute

    async def delay_first_write(db, statement, *args, **kwargs):
        if not queued.is_set() and statement.is_update:
            queued.set()
            await resume.wait()
        return await execute(db, statement, *args, **kwargs)

    async with d.session() as db:
        dialect = db.get_bind().dialect

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "execute", delay_first_write)
        before = utcnow()
        task = asyncio.create_task(
            d.abort_batch(plan.batch_id, wait_for_completion=False)
        )
        try:
            await asyncio.wait_for(queued.wait(), 5)
            after = utcnow()
            assert await d.store.expire_item(plan.item_id, reason="来源已失效")
            target = (await d.store.get_item(plan.item_id)).targets[0]
            assert target.owner_batch_id is None
        finally:
            resume.set()
            if rollback:
                with _rollback_abort(dialect):
                    await task
            else:
                assert (await task).abort_requested
    await d.abort_batch(plan.batch_id, wait_for_completion=False)
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        if rollback:
            assert member.stop_reason == "source_expired"
            assert ensure_utc(member.stopped_at) >= after
        else:
            assert member.stop_reason == "aborted"
            assert before <= ensure_utc(member.stopped_at) <= after
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert (audit.action, audit.outcome) == ("expire", "expired")
        assert not await db.scalar(select(PushAttempt))


async def test_old_batch_abort_cannot_stop_another_approval_of_same_target(
    platform_env,
):
    d, _, _ = await _online(platform_env)
    item = (await d.store.enqueue(claim_request("10001"))).item_id
    original, _ = await claim(d.session, d.store, [item])
    assert await d.store.finalize_item_after_attempt(item, batch_id=original)
    current, _ = await claim(d.session, d.store, [item])
    assert (await d.abort_batch(original, wait_for_completion=False)).abort_requested
    async with d.session() as db:
        target = await db.scalar(select(PushQueueTarget))
        assert target.owner_batch_id == current
        assert not (await db.get(PushBatch, current)).abort_requested
        for bid in (original, current):
            member = await db.get(PushPlanTarget, (bid, target.id))
            assert member.stop_reason is None and member.stopped_at is None


async def test_rollback_during_claim_can_still_complete(platform_env, monkeypatch):
    d, handler, plan = await _approved(platform_env)
    entered, resume = asyncio.Event(), asyncio.Event()
    take_job = outbox.take_job

    async def delayed_claim(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await take_job(*args, **kwargs)

    async with d.session() as db:
        dialect = db.get_bind().dialect

    monkeypatch.setattr(outbox, "take_job", delayed_claim)
    task = d.start_auto(plan)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with _rollback_abort(dialect):
            await d.abort_batch(plan.batch_id)
    finally:
        resume.set()
        await asyncio.wait_for(task, 5)
    batch = await d.get_batch(plan.batch_id)
    assert not batch.abort_requested and batch.status == "completed"
    assert len(handler.sent_log) == 1
    async with d.session() as db:
        assert (await db.scalar(select(PushPlanTarget))).stop_reason is None
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]


@pytest.mark.parametrize("rollback", [False, True])
async def test_abort_fences_existing_permit_before_yielding(platform_env, rollback):
    d, handler, plan = await _approved(platform_env)
    async with d.session() as db:
        dialect = db.get_bind().dialect
    permits = []

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        command = asyncio.create_task(
            d.abort_batch(plan.batch_id, wait_for_completion=False),
            eager_start=True,
        )
        permits.append(can_send.take_permit())
        if rollback:
            with _rollback_abort(dialect):
                await command
        else:
            assert (await command).abort_requested
        await can_send.not_sent()
        if not rollback:
            return TargetSendResult(False, actually_attempted=False)
        assert await can_send.before_part()
        permits.append(can_send.take_permit())
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    assert permits == ([False, True] if rollback else [False])
    async with d.session() as db:
        attempts = list(
            await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        )
        assert attempts == (["not_sent", "confirmed"] if rollback else ["not_sent"])
