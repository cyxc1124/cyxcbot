"""A policy transaction cannot backdate an automatic stop."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from sqlalchemy.util import await_only
from test_push_collection import _online, _stage

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushTargetClock,
)
from shared.push import CHANNEL_ONEBOT, TargetSendResult, ensure_utc, outbox
from shared.push.policy import TIMEOUT_KEY, DeadlineChange, PolicyActivation


async def _approved(env):
    d, handler, _ = await _online(env, 10)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(
        d,
        context,
        replace(claim_request("10001"), event_time=utcnow() - timedelta(minutes=2)),
    )
    return d, handler, plan


@pytest.mark.parametrize("loss_before", [True, False])
@pytest.mark.parametrize("result", ["commit", "rollback", "lost_ack"])
async def test_policy_commit_and_delayed_disconnect(
    platform_env, monkeypatch, loss_before, result
):
    d, handler, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    async with d.session() as db:
        dialect = db.get_bind().dialect
    commit = dialect.do_commit
    times = {}

    def intercept(connection):
        times["before"] = utcnow()
        if result == "rollback":
            raise OSError("policy rollback")
        commit(connection)
        times["committed"] = utcnow()
        if result == "lost_ack":
            raise OSError("policy lost ack")

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        with monkeypatch.context() as mp:
            mp.setattr(dialect, "do_commit", intercept)
            if result == "commit":
                await cfg.set_settings({TIMEOUT_KEY: "1"})
            else:
                with pytest.raises(OSError, match="policy"):
                    await cfg.set_settings({TIMEOUT_KEY: "1"})
        times["after"] = utcnow()
        times["loss"] = times["before" if loss_before else "after"]
        # Retain the original observation even when persistence runs after
        # both a tightening and a subsequent relaxation.
        await cfg.set_settings({TIMEOUT_KEY: "0"})
        await cfg.reload()
        await d.channel_service.record_channel_disconnected(
            CHANNEL_ONEBOT, still_connected=False, at=times["loss"]
        )
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    assert cfg.push_active_timeout == 0
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        stopped = ensure_utc(member.stopped_at)
        if loss_before or result == "rollback":
            assert (member.stop_reason, stopped) == ("channel_lost", times["loss"])
        else:
            assert member.stop_reason == "deadline"
            assert times["committed"] <= stopped <= times["after"]
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]
        assert await db.scalar(select(PushTargetClock.last_sent_at))


async def test_relaxation_does_not_revive_an_unused_permit(platform_env):
    d, handler, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    permits = []

    async def send(*args, can_send, **kwargs):
        assert await can_send.before_part()
        await cfg.set_settings({TIMEOUT_KEY: "1"})
        await cfg.set_settings({TIMEOUT_KEY: "0"})
        await cfg.reload()
        permits.append(can_send.take_permit())
        await can_send.not_sent()
        permits.append(await can_send.before_part())
        return TargetSendResult(False, actually_attempted=False)

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    assert permits == [False, False]
    async with d.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == ["not_sent"]
        assert not await db.scalar(select(PushTargetClock.last_sent_at))
        assert await db.scalar(select(PushPlanTarget.stop_reason)) == "deadline"


def test_original_cutoff_still_applies_while_commit_waits():
    start = utcnow()
    original = start + timedelta(seconds=1)
    activation = PolicyActivation(1, at=original + timedelta(seconds=1))
    change = DeadlineChange(start, original, activation)
    assert change.effective() == original


@pytest.mark.parametrize("stop", ["disconnect", "abort", "expire", "unsubscribe"])
async def test_independent_stop_sees_commit_before_writer_ack(
    platform_env, monkeypatch, stop
):
    d, handler, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    async with d.session() as db:
        dialect = db.get_bind().dialect
    commit = dialect.do_commit
    visible, resume = asyncio.Event(), asyncio.Event()
    times = {}

    def intercept(connection):
        commit(connection)
        if not visible.is_set():
            times["committed"] = utcnow()
            visible.set()
            await_only(resume.wait())
            raise OSError("ack lost")

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        with monkeypatch.context() as mp:
            mp.setattr(dialect, "do_commit", intercept)
            save = asyncio.create_task(cfg.set_settings({TIMEOUT_KEY: "1"}))
            try:
                await visible.wait()
                async with d.session() as reader:
                    job = await reader.get(PushDispatchJob, plan.batch_id)
                    assert ensure_utc(job.auto_deadline_at) <= utcnow()
                times["observed"] = utcnow()
                if stop == "disconnect":
                    await d.channel_service.record_channel_disconnected(
                        CHANNEL_ONEBOT, still_connected=False
                    )
                elif stop == "abort":
                    await d.abort_batch(plan.batch_id, wait_for_completion=False)
                elif stop == "expire":
                    await d.store.expire_item(plan.item_id, reason="已关闭")
                else:
                    async with d.session() as db, db.begin():
                        await d.store.revoke_removed(
                            db, "dynamic_monitor", "100", set()
                        )
            finally:
                resume.set()
                with pytest.raises(OSError, match="ack lost"):
                    await save
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    await d.reconcile()
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        assert member.stop_reason == "deadline"
        assert times["committed"] <= ensure_utc(member.stopped_at) <= times["observed"]
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]


@pytest.mark.parametrize("lost_reply", [False, True])
@pytest.mark.parametrize("disconnect_first", [False, True])
async def test_refused_claim_observes_committed_cutoff_before_writer_reply(
    platform_env, monkeypatch, lost_reply, disconnect_first
):
    d, _, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    async with d.session() as db:
        dialect = db.get_bind().dialect
    commit = dialect.do_commit
    visible, resume = asyncio.Event(), asyncio.Event()

    def delay(connection):
        commit(connection)
        if not visible.is_set():
            visible.set()
            await_only(resume.wait())
            if lost_reply:
                raise OSError("policy reply lost")

    async def disconnect():
        await d.channel_service.record_channel_disconnected(
            CHANNEL_ONEBOT, still_connected=False
        )

    with monkeypatch.context() as patch:
        patch.setattr(dialect, "do_commit", delay)
        save = asyncio.create_task(cfg.set_settings({TIMEOUT_KEY: "1"}))
        try:
            await asyncio.wait_for(visible.wait(), 5)
            if disconnect_first:
                await disconnect()
            before = utcnow()
            async with d.session() as db:
                assert (
                    await outbox.take_job(
                        db, plan.batch_id, d._run_id, "worker", ticket=plan.ticket
                    )
                    is None
                )
                observed = cfg.pending_push_activation.at
                if not disconnect_first:
                    assert observed and before <= observed <= utcnow()
                await db.rollback()
            if not disconnect_first:
                await disconnect()
        finally:
            resume.set()
            if lost_reply:
                with pytest.raises(OSError, match="policy reply lost"):
                    await save
            else:
                await save
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        audit = await db.scalar(select(PushDeliveryRecord))
        if disconnect_first:
            assert (member.stop_reason, audit.outcome) == ("channel_lost", "aborted")
        else:
            assert (member.stop_reason, audit.outcome) == ("deadline", "failed")
            assert ensure_utc(member.stopped_at) == observed
        assert not await db.scalar(select(PushAttempt))


async def test_policy_rollback_does_not_leak_observers_across_transactions(
    platform_env,
):
    from shared.push.policy import apply_policy_update, read_policy

    d, _, plan = await _approved(platform_env)
    cfg = platform_env["cfg"]
    async with d.session() as db:
        async with db.begin():
            current = await read_policy(db, lock=True)
            await apply_policy_update(db, {TIMEOUT_KEY: "1"}, current)
            job = await db.get(PushDispatchJob, plan.batch_id)
            assert ensure_utc(job.auto_deadline_at) <= utcnow()
            assert await outbox._lock_job(db, plan.batch_id) == ensure_utc(
                job.auto_deadline_at
            )
            assert cfg.pending_push_activation.at is None
            await db.rollback()
        assert cfg.pending_push_activation is None
        async with db.begin():
            job = await db.get(PushDispatchJob, plan.batch_id)
            assert ensure_utc(job.auto_deadline_at) > utcnow()
