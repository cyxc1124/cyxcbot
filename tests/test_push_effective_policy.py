"""Runtime policy writes, activation and deadlines without a management server."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_dispatcher import dispatcher_env as _dispatcher_env
from test_push_maintenance import request

from shared.config import service
from shared.db.defaults import utcnow
from shared.db.models import PushBatch, PushDispatchJob, SystemSetting
from shared.push import approvals, dispatcher, ensure_utc, outbox, policy

dispatcher_env = _dispatcher_env
INTERVAL = "push_target_interval_seconds"
RATE = "push_auto_rate_limit_enabled"
TIMEOUT = policy.TIMEOUT_KEY


@pytest.fixture
async def runtime(dispatcher_env, monkeypatch):
    _, sender, *_ = dispatcher_env
    cfg = service.ConfigService()
    monkeypatch.setattr(service.ConfigService, "_instance", cfg)
    monkeypatch.setattr(service, "get_session", sender.session)
    monkeypatch.setattr(dispatcher, "_dispatcher_instance", sender)
    await cfg.load()
    return cfg, sender


async def test_legacy_load_uses_the_same_limits_as_approval(runtime):
    cfg, sender = runtime
    async with sender.session() as db, db.begin():
        for key, value in ((INTERVAL, "9999"), (RATE, "on"), (TIMEOUT, "-2")):
            db.add(SystemSetting(key=key, value=value))
        await db.flush()
        saved = await policy.read_policy(db)
    snapshot = await cfg.load()
    assert (
        cfg.push_effective
        == saved.values()
        == {
            INTERVAL: 3600,
            RATE: True,
            TIMEOUT: 0,
        }
    )
    assert cfg.push_effective_version == 0
    assert cfg.push_auto_interval == snapshot.push_target_interval_seconds == 3600
    with pytest.raises(ValueError):
        await cfg.set_settings({policy.VERSION_KEY: "0"})


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_failed_callbacks_preserve_the_strictest_limits(runtime, failure):
    cfg, sender = runtime
    await cfg.set_settings({INTERVAL: "1"})
    await cfg.reload()
    applied = cfg.push_effective

    async def fail(_):
        raise failure()

    unregister = cfg.register_reload_callback(fail)
    for values in (
        {INTERVAL: "12", RATE: "true", TIMEOUT: "3"},
        {INTERVAL: "2", RATE: "false", TIMEOUT: "0"},
    ):
        previous = cfg.push_policy_changed
        await cfg.set_settings(values)
        assert previous.is_set()
        pending = cfg.push_policy_changed
        await cfg.reload()
        assert cfg.push_policy_changed is pending and not pending.is_set()
        assert cfg.push_policy_pending and cfg.push_effective_version == 1
        assert cfg.push_effective == applied
        assert cfg.push_active_timeout == 3
        assert cfg.push_auto_interval == cfg.pending_release_interval == 12

    async with sender.session() as db:
        saved = await policy.read_policy(db)
    assert saved.version == 3 and saved.push_target_interval_seconds == 2
    assert saved.automatic_rate(cfg.push_auto_interval, interval=2, enabled=False) == (
        12,
        True,
    )

    item = await sender.store.enqueue(request("701", "10001"))

    async def release(expected):
        return await approvals.approve_release(
            sender.store,
            sender.session,
            [item.item_id],
            run_id="policy-test",
            resolve_interval=sender._resolve_interval,
            expected_interval_seconds=expected,
            epochs=sender._epochs(),
            closing=lambda: False,
        )

    with pytest.raises(approvals.IntervalConflict):
        await release(2)
    accepted = await release(12)
    assert accepted.accepted_ids == [item.item_id]

    unregister()
    await cfg.reload()
    assert pending.is_set() and not cfg.push_policy_changed.is_set()
    assert cfg.push_effective_version == 3 and not cfg.push_policy_pending
    assert cfg.push_effective == saved.values()
    assert (
        cfg.push_active_timeout
        == cfg.pending_release_interval
        == cfg.push_auto_interval
        == 0
    )
    async with sender.session() as db:
        assert (await db.get(PushBatch, accepted.batch_id)).interval_seconds == 12


async def test_old_callback_cannot_publish_over_a_newer_write(runtime):
    cfg, _ = runtime
    await cfg.set_settings({INTERVAL: "12", RATE: "true", TIMEOUT: "2"})
    await cfg.load()
    await cfg.set_settings({INTERVAL: "2", TIMEOUT: "0"})
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delay(_):
        entered.set()
        await resume.wait()

    cfg.register_reload_callback(delay)
    task = asyncio.create_task(cfg.reload())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await cfg.set_settings({INTERVAL: "8", TIMEOUT: "6"})
    finally:
        resume.set()
        await task
    assert cfg.push_policy_pending and cfg.push_effective_version == 1
    assert cfg.push_auto_interval == 12 and cfg.push_active_timeout == 2
    changed = cfg.push_policy_changed
    await cfg.reload()
    assert changed.is_set() and cfg.push_effective_version == 3
    assert cfg.push_auto_interval == 8 and cfg.push_active_timeout == 6
    current = cfg.push_policy_changed
    await cfg.reload()
    assert not current.is_set()


@pytest.mark.parametrize("claimed", [False, True])
async def test_committed_cutoff_shortens_only_the_approved_window(
    runtime, monkeypatch, claimed
):
    cfg, sender = runtime
    published = utcnow() - timedelta(seconds=54)
    deadline = published + timedelta(minutes=1)
    notices = []
    monkeypatch.setattr(sender, "tighten_deadlines", notices.append)
    event = replace(
        request("772", "10001", event_type="video" if claimed else "dynamic"),
        event_time=published,
        event_time_reliable=True,
    )
    async with sender.session() as db, db.begin():
        plan = await approvals.stage_event(
            sender.store,
            event,
            session=db,
            run_id=sender._run_id,
            auto_targets={("group", "10001")},
            interval_seconds=11,
            auto_rate_limit_enabled=True,
            epochs=sender._epochs(),
            closing=lambda: False,
        )
        assert plan.ticket
        if claimed:
            await db.flush()
            claim = await outbox.take_job(
                db, plan.batch_id, sender._run_id, "worker", ticket=plan.ticket
            )
            assert claim

    async with sender.session() as db, db.begin():
        current = await policy.read_policy(db, lock=True)
        async with db.begin_nested() as savepoint:
            await policy.apply_policy_update(db, {TIMEOUT: "1"}, current)
            assert not notices
            await savepoint.rollback()
    assert not notices
    async with sender.session() as db:
        assert (await db.get(PushDispatchJob, plan.batch_id)).auto_deadline_at is None

    await cfg.set_settings({TIMEOUT: "1"})
    assert notices == [{plan.batch_id: deadline}]
    await cfg.set_settings({TIMEOUT: "0"})
    await cfg.reload()
    assert cfg.push_active_timeout == 0
    async with sender.session() as db:
        job = await db.get(PushDispatchJob, plan.batch_id)
        assert ensure_utc(job.auto_deadline_at) == deadline
        assert ensure_utc(job.expires_at) == (claim.expires_at if claimed else deadline)
        assert job.auto_rate_limit_enabled
        assert (await db.get(PushBatch, plan.batch_id)).interval_seconds == 11


@pytest.mark.parametrize("committed", [False, True])
async def test_write_after_uncertain_commit_observes_only_durable_limits(
    runtime, monkeypatch, committed
):
    import aiosqlite

    cfg, sender = runtime
    await cfg.set_settings({INTERVAL: "1"})
    await cfg.reload()
    previous = cfg.push_policy_changed
    commit = aiosqlite.Connection.commit

    async def fail(connection):
        if committed:
            await commit(connection)
        raise OSError("no commit acknowledgement")

    with monkeypatch.context() as mp:
        mp.setattr(aiosqlite.Connection, "commit", fail)
        with pytest.raises(OSError, match="no commit acknowledgement"):
            await cfg.set_settings({INTERVAL: "12", RATE: "true", TIMEOUT: "3"})

    assert not previous.is_set()
    async with sender.session() as db:
        saved = await policy.read_policy(db)
    assert saved.version == (2 if committed else 1)
    await cfg.set_settings({INTERVAL: "2", RATE: "false", TIMEOUT: "0"})
    assert cfg.pending_release_interval == (12 if committed else 2)
    assert cfg.push_active_timeout == (3 if committed else 0)
    assert cfg.push_auto_interval == (12 if committed else 0)
    assert cfg.push_policy_pending and cfg.push_effective_version == 1
    await cfg.reload()
    assert (
        not cfg.push_policy_pending and cfg.push_effective_version == saved.version + 1
    )
    assert cfg.push_auto_interval == cfg.push_active_timeout == 0


async def test_reload_wakes_all_waiting_targets_only_relaxing_the_live_limit(
    runtime, dispatcher_env
):
    from shared.push import TargetRateLimiter

    cfg, _ = runtime
    *_, clock = dispatcher_env
    await cfg.set_settings({INTERVAL: "12", RATE: "true"})
    await cfg.reload()

    sleeps = asyncio.Queue()

    async def sleep(seconds):
        sleeps.put_nowait(seconds)
        await clock.sleep(seconds)

    limiter = TargetRateLimiter(clock=clock, sleep=sleep)
    start = clock()

    async def wait(target, approved):
        async with limiter.acquire_slot(
            "onebot",
            "group",
            target,
            mode="auto",
            interval_seconds=approved,
            auto_rate_limit_enabled=bool(approved),
            live_interval=lambda: cfg.push_auto_interval,
            interval_changed=lambda: cfg.push_policy_changed,
        ) as lease:
            lease.mark_sent()
            await lease.wait()
            return clock() - start

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        free = tasks.create_task(wait("10001", 0))
        limited = tasks.create_task(wait("10002", 5))
        assert [await sleeps.get(), await sleeps.get()] == [12, 12]
        clock.now += 1
        await cfg.set_settings({INTERVAL: "2"})
        assert [await sleeps.get(), await sleeps.get()] == [11, 11]
        await cfg.reload()
        assert sorted([await sleeps.get(), await sleeps.get()]) == [1, 4]
        assert not free.done() and not limited.done()
        await clock.advance_to_next()
        assert await free == 2 and not limited.done()
        await clock.advance_to_next()
        assert await limited == 5
