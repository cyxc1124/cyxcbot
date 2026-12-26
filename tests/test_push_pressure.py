"""Exercise contention through native OneBot and QQ SDKs with local HTTP endpoints."""

import asyncio
import json
from collections import Counter
from dataclasses import dataclass, field, replace
from time import monotonic

import pytest
from nonebot.drivers import Response
from sqlalchemy import select
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _onebot
from test_push_sdk_hooks import _http_bot, _qq_bot
from test_push_waits import _Network

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushQueueTarget, PushTargetClock
from shared.push.execution import BatchExecution


@dataclass
class Batch:
    groups: set[str]
    at_all: bool
    hold: int
    item_id: int
    batch_id: int = 0
    started: float = field(default_factory=monotonic)
    checks: int = 0
    posts: list[str] = field(default_factory=list)
    times: list[float] = field(default_factory=list)
    receipts: list[str] = field(default_factory=list)
    last_receipt: float = 0.0
    waiting: asyncio.Event = field(default_factory=asyncio.Event)
    full: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)


class Traffic:
    def __init__(self, env, monkeypatch):
        self.env = env
        self.dispatcher = env["dispatcher"]
        self.batches: list[Batch] = []
        self.by_group: dict[str, Batch] = {}
        self.eligible: dict[str, float] = {}
        self.roles = Counter()
        self.mentions = Counter()
        _onebot(env, monkeypatch, None)
        self.handler = self.dispatcher.get_handler("dynamic_monitor")
        validate = self.handler.validate_before_release

        async def counted(item):
            self.batches[int(item.event_id)].checks += 1
            return await validate(item)

        self.handler.validate_before_release = counted
        acquire = BatchExecution._acquire_network

        async def observe_contention(run, stack, target, revalidate):
            self.eligible.setdefault(target.target_id, monotonic())
            if (
                run.dispatcher._network.locked()
                or run.dispatcher._channel_network[target.channel].locked()
            ):
                self.by_group[target.target_id].waiting.set()
            return await acquire(run, stack, target, revalidate)

        monkeypatch.setattr(BatchExecution, "_acquire_network", observe_contention)
        one = _http_bot(monkeypatch, [])
        one.adapter.driver.request.side_effect = self._onebot
        interval = outbound._OFFICIAL_MIN_INTERVAL
        qq = _qq_bot(monkeypatch, [])
        # The hook fixture disables throttling. Keep the production interval here.
        monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", interval)
        assert interval == 3
        original = qq.adapter.request

        async def official(request):
            if request.url.path.endswith("/messages"):
                await self._post(request.url.path.split("/")[-2])
            return await original(request)

        qq.adapter.request = official

    async def _onebot(self, request):
        body = json.loads(request.content)
        group = str(body["group_id"])
        if request.url.path == "/get_group_member_info":
            self.roles[group] += 1
            return Response(200, content=b'{"status":"ok","data":{"role":"admin"}}')
        assert request.url.path == "/send_group_msg"
        if body["message"][0] == {"type": "at", "data": {"qq": "all"}}:
            self.mentions[group] += 1
        await self._post(group)
        return Response(200, content=b'{"status":"ok","data":{"message_id":123}}')

    async def _post(self, group):
        batch = self.by_group[group]
        batch.posts.append(group)
        batch.times.append(monotonic())
        if len(batch.posts) <= batch.hold:
            if len(batch.posts) == batch.hold:
                batch.full.set()
            await batch.resume.wait()
        await asyncio.sleep(0.01)
        batch.receipts.append(group)
        batch.last_receipt = monotonic()

    async def enqueue(self, channel, count, *, at_all=False, hold=0):
        prefix = "OPENID_" if channel == "qq" else ""
        first = 20001 + len(self.by_group)
        groups = [f"{prefix}{first + n}" for n in range(count)]
        self.handler.active_groups["100"].update(groups)
        request = replace(_claim_request(*groups), event_id=str(len(self.batches)))
        item_id = (await self.dispatcher.store.enqueue(request)).item_id
        batch = Batch(set(groups), at_all, hold, item_id)
        self.by_group.update(dict.fromkeys(groups, batch))
        self.batches.append(batch)
        return batch

    async def submit(self, channel, count, *, at_all=False, hold=0):
        batch = await self.enqueue(channel, count, at_all=at_all, hold=hold)
        result = await self.dispatcher.release_items([batch.item_id], at_all=at_all)
        assert result.batch_id
        batch.batch_id = result.batch_id
        return batch

    async def wait(self, *batches):
        await asyncio.gather(
            *(self.dispatcher.wait_for_batch(b.batch_id) for b in batches)
        )

    async def verify(self, aborted=None):
        dispatcher = self.dispatcher
        for batch in self.batches:
            sent = set(batch.posts)
            assert sent and len(batch.posts) == len(sent)
            assert Counter(batch.receipts) == Counter(batch.posts)
            status = (await dispatcher.get_batch(batch.batch_id)).status
            if batch is aborted:
                assert sent < batch.groups and status == "aborted"
            else:
                assert sent == batch.groups and status == "completed"
            row = await dispatcher.store.get_item(batch.item_id)
            assert row.status == ("pending" if batch is aborted else "completed")
            assert {t.target_id for t in row.targets} == batch.groups
            for target in row.targets:
                group = target.target_id
                assert target.owner_batch_id is None and target.in_flight_part is None
                if group in sent:
                    assert target.status == "sent"
                    assert self.roles[group] == int(batch.at_all)
                else:
                    # Cancellation inside the SDK can leave a retryable failure.
                    assert target.status in {"pending", "failed"}
                assert (target.sent_at is not None) == (group in sent)
                assert target.part_progress == int(group in sent)
                assert self.mentions[group] == int(group in sent and batch.at_all)
            # The admin detail view only exposes the last 50 attempts.
            async with dispatcher.session() as db:
                attempts = (
                    await db.execute(
                        select(PushQueueTarget.target_id, PushAttempt.status)
                        .join(PushAttempt, PushAttempt.target_pk == PushQueueTarget.id)
                        .where(
                            PushAttempt.batch_id == batch.batch_id,
                            PushQueueTarget.item_id == batch.item_id,
                        )
                    )
                ).all()
            assert all(status in {"confirmed", "not_sent"} for _, status in attempts)
            assert Counter(
                gid for gid, status in attempts if status == "confirmed"
            ) == Counter(batch.posts)
        async with dispatcher.session() as db:
            clocks = await db.scalars(select(PushTargetClock.target_id))
            assert set(clocks) == {gid for batch in self.batches for gid in batch.posts}
        assert not any(
            state.busy or state.waiters
            for state in dispatcher.rate_limiter._targets.values()
        )
        assert not dispatcher._active_batches and not dispatcher._checks
        assert dispatcher._role_queries._value == dispatcher._uploads._value == 16
        assert all(
            slots._value == 16 for slots in dispatcher._validation_slots.values()
        )
        assert all(slots._value == 2 for slots in dispatcher._final_checks.values())
        # With immediate validation and no transport errors, a single recipient
        # should never cause hundreds of fresh checks while waiting for one slot.
        for batch in self.batches:
            assert 0 < batch.checks <= 10 * len(batch.groups), (
                batch.batch_id,
                batch.checks,
            )


@pytest.fixture
async def traffic(api_env, monkeypatch):
    load = Traffic(api_env, monkeypatch)
    try:
        yield load
    finally:
        for batch in load.batches:
            batch.resume.set()
        if load.dispatcher._active_batches:
            await load.dispatcher.shutdown()


@pytest.mark.parametrize("channel", ["qq", "onebot"])
async def test_waiting_senders_make_progress(traffic, channel):
    """Scale down the six-times oversubscribed case for ordinary CI."""
    dispatcher = traffic.dispatcher
    dispatcher._network = asyncio.Semaphore(2)
    async with asyncio.timeout(12):
        burst = await traffic.submit(channel, 12, hold=2, at_all=channel == "onebot")
        await burst.full.wait()
        peer = await traffic.submit("onebot" if channel == "qq" else "qq", 1)
        await asyncio.gather(burst.waiting.wait(), peer.waiting.wait())
        assert len(burst.posts) == 2 and not peer.posts
        burst.resume.set()
        await traffic.wait(burst, peer)
    assert dispatcher._network._value == 2
    await traffic.verify()


async def test_slow_recheck_allows_peer_in_same_batch(traffic):
    """One remote validation must not hold the batch queue while a slot is free."""
    dispatcher = traffic.dispatcher
    network = dispatcher._network = _Network()
    slow = await traffic.enqueue("qq", 1)
    peer = await traffic.enqueue("onebot", 1, hold=1)
    checking, resume = asyncio.Event(), asyncio.Event()
    validate = traffic.handler.validate_before_release

    async def intercept(item):
        if item.id == peer.item_id:
            await network.waiting.wait()
        elif network.waiting.is_set():
            checking.set()
            await resume.wait()
        return await validate(item)

    traffic.handler.validate_before_release = intercept
    try:
        async with asyncio.timeout(5):
            async with network:
                result = await dispatcher.release_items([slow.item_id, peer.item_id])
                slow.batch_id = peer.batch_id = result.batch_id
                await network.waiting.wait()
            await checking.wait()
            await peer.full.wait()
            assert not slow.posts
    finally:
        peer.resume.set()
        resume.set()
    await asyncio.wait_for(traffic.wait(slow), 5)
    assert network._value == 1
    await traffic.verify()


@pytest.mark.parametrize("busy", [True, False])
async def test_render_write_contention_never_replays_transport(
    traffic, monkeypatch, busy
):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    dispatcher = traffic.dispatcher
    store = dispatcher.store
    freeze = store.freeze_render
    attempts = []

    async def contend(*args, **kwargs):
        attempts.append((args, dispatcher._network._value))
        if len(attempts) == 1:
            error = sqlite3.OperationalError("fixture")
            error.sqlite_errorcode = (
                sqlite3.SQLITE_BUSY if busy else sqlite3.SQLITE_ERROR
            )
            raise OperationalError("UPDATE", {}, error)
        return await freeze(*args, **kwargs)

    monkeypatch.setattr(store, "freeze_render", contend)
    batch = await traffic.submit("onebot", 1)
    await traffic.wait(batch)
    assert attempts[0][1] == 15
    assert dispatcher._network._value == 16
    if busy:
        assert attempts == [(attempts[0][0], 15), (attempts[0][0], 16)]
        await traffic.verify()
    else:
        assert len(attempts) == 1 and not batch.posts
        assert (await store.get_item(batch.item_id)).status == "pending"


@pytest.mark.parametrize("after_commit", [False, True])
async def test_contended_reservation_retries_only_before_handoff(
    traffic, monkeypatch, after_commit
):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    dispatcher = traffic.dispatcher
    store = dispatcher.store
    reserve = store.reserve_part
    attempts = []

    async def contend(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            if after_commit:
                assert await reserve(*args, **kwargs)
            error = sqlite3.OperationalError("injected contention")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("UPDATE", {}, error)
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(store, "reserve_part", contend)
    batch = await traffic.submit("onebot", 1)
    await traffic.wait(batch)
    assert dispatcher._network._value == 16
    if not after_commit:
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        await traffic.verify()
    else:
        assert len(attempts) == 1 and not batch.posts
        assert (await store.get_item(batch.item_id)).status == "pending"
        async with dispatcher.session() as db:
            assert (await db.scalars(select(PushAttempt.status))).all() == ["not_sent"]
            assert (await db.scalars(select(PushTargetClock))).all() == []


@pytest.mark.parametrize("shutdown_timeout", [0.1, 0.5])
async def test_shutdown_persists_receipts_after_send_deadline(
    traffic, monkeypatch, shutdown_timeout
):
    from sqlalchemy import text

    from shared.push.execution import _PartGuard

    dispatcher = traffic.dispatcher
    async with dispatcher.session() as db:
        if db.get_bind().dialect.name != "sqlite":
            pytest.skip("requires a SQLite writer lock")
    all_received = asyncio.Event()
    received = set()
    finish = _PartGuard.finish_part

    async def observe(guard, *args, **kwargs):
        if kwargs.get("receipt") == "confirmed":
            received.add(guard.target.id)
            if len(received) == 16:
                all_received.set()
        return await finish(guard, *args, **kwargs)

    monkeypatch.setattr(_PartGuard, "finish_part", observe)
    async with asyncio.timeout(15):
        onebot = await traffic.submit("onebot", 8, hold=8)
        official = await traffic.submit("qq", 8, hold=8)
        await asyncio.gather(onebot.full.wait(), official.full.wait())
        async with dispatcher.session() as db, db.begin():
            await db.execute(text("BEGIN IMMEDIATE"))
            onebot.resume.set()
            official.resume.set()
            await all_received.wait()
            first_stop = asyncio.create_task(
                dispatcher.shutdown(timeout=shutdown_timeout)
            )
            await asyncio.sleep(shutdown_timeout + 0.1)
            assert not first_stop.done()
            second_stop = asyncio.create_task(dispatcher.shutdown(timeout=0.1))
            await asyncio.sleep(0.15)
        await asyncio.gather(first_stop, second_stop)
        await traffic.verify()
        assert await dispatcher.store.recover_interrupted_items() == (0, 0)
        assert dispatcher._network._value == 16
