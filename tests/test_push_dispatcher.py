"""Tests for PR 2 (#458): push dispatcher, cross-plugin rate limiter, abort, and resume."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from push_collection import stage_collected
from push_test_database import initialize_push_database
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.db.base import Model  # noqa: E402
from shared.db.models import PushQueueItem, PushQueueTarget  # noqa: E402
from shared.push import (  # noqa: E402
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_RUNNING,
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_TWEET,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    REASON_OFFLINE_BACKLOG,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    ChannelAvailabilityService,
    DispatchAbortedError,
    PlannedTarget,
    PreparedPushMessage,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    ReleaseValidationResult,
    TargetRateLimiter,
    TargetSendResult,
    resolve_effective_start,
    validate_dynamic_online_push_timeout,
    validate_push_target_interval,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import dispatcher as dispatcher_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402
from shared.push import rate_limiter as rate_limiter_mod  # noqa: E402


class _VirtualClock:
    """Deterministic virtual clock + sleeper for fast, exact rate-limit testing."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self._waiters: list[tuple[float, int, asyncio.Future[None]]] = []
        self._seq = 0
        self._changed = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        self._waiters.append((self.now + delay, self._seq, fut))
        self._waiters.sort(key=lambda entry: (entry[0], entry[1]))
        self._changed.set()
        try:
            await fut
        finally:
            self._waiters = [w for w in self._waiters if w[2] is not fut]

    async def advance_to_next(self) -> float | None:
        """Advance virtual time to the earliest pending sleeper and wake it."""
        await asyncio.sleep(0)
        active = [w for w in self._waiters if not w[2].done()]
        if not active:
            return None
        target_time = active[0][0]
        self.now = max(self.now, target_time)
        to_wake = [w for w in active if w[0] <= self.now]
        for entry in to_wake:
            if not entry[2].done():
                entry[2].set_result(None)
        await asyncio.sleep(0)
        return self.now

    async def wait_for_sleepers(self, count: int = 1, *, timeout: float = 5.0) -> None:
        try:
            async with asyncio.timeout(timeout):
                while sum(not w[2].done() for w in self._waiters) < count:
                    self._changed.clear()
                    await self._changed.wait()
        except TimeoutError:
            raise TimeoutError(
                f"Timed out waiting for {count} virtual sleepers"
            ) from None

    async def drive_until(self, awaitable, *, timeout: float = 5.0):
        """Run *awaitable* while advancing virtual time whenever tasks are sleeping."""
        task = asyncio.ensure_future(awaitable)

        def wake(_):
            self._changed.set()

        task.add_done_callback(wake)
        try:
            async with asyncio.timeout(timeout):
                while not task.done():
                    self._changed.clear()
                    if await self.advance_to_next() is None:
                        await self._changed.wait()
        except TimeoutError:
            task.cancel()
            raise TimeoutError("Timed out driving virtual clock") from None
        finally:
            task.remove_done_callback(wake)
        return await task


class _FakeHandler:
    def __init__(
        self,
        *,
        active_groups: dict[str, set[str]],
        active_users: dict[str, set[str]] | None = None,
        clock: _VirtualClock | None = None,
        on_send=None,
        validation_fn=None,
        prepare_fn=None,
        official_parts: int = 1,
    ) -> None:
        self.active_groups = active_groups
        self.active_users = active_users or {}
        self.clock = clock
        self.on_send = on_send
        self.validation_fn = validation_fn
        self.prepare_fn = prepare_fn
        self.official_parts = official_parts
        self.sent_log: list[dict[str, Any]] = []

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        return (
            set(self.active_groups.get(source_key, set())),
            set(self.active_users.get(source_key, set())),
        )

    async def validate_before_release(
        self, item: PushQueueItem
    ) -> ReleaseValidationResult:
        if self.validation_fn is not None:
            return await self.validation_fn(item)
        return ReleaseValidationResult(status="valid")

    async def prepare_message(
        self, item: PushQueueItem, *, at_all: bool
    ) -> PreparedPushMessage:
        if self.prepare_fn is not None:
            return await self.prepare_fn(item, at_all=at_all)
        return PreparedPushMessage(
            payload={"event_id": item.event_id, "at_all": at_all},
            frozen_segments=True,
            fingerprint=f"body:{item.event_id}",
            total_parts_by_channel={
                CHANNEL_ONEBOT: 1,
                CHANNEL_OFFICIAL_QQ: self.official_parts,
            },
        )

    async def send_to_target(
        self,
        item: PushQueueItem,
        prepared: PreparedPushMessage,
        target: PushQueueTarget,
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent,
        can_send,
    ) -> TargetSendResult:
        if self.on_send is not None:
            res = await self.on_send(
                item,
                prepared,
                target,
                at_all=at_all,
                effective_start=effective_start,
                on_part_sent=on_part_sent,
                can_send=can_send,
            )
        else:
            total = prepared.total_parts_by_channel[target.channel] + int(
                at_all and target.channel in prepared.at_all_prefix_channels
            )
            for index in range(effective_start, total):
                if not await can_send.before_part() or not can_send.take_permit():
                    return TargetSendResult(
                        success=False,
                        part_progress=index,
                        actually_attempted=index > effective_start,
                    )
                await on_part_sent(index + 1)
            res = TargetSendResult(success=True, part_progress=total, total_parts=total)
        self.sent_log.append(
            {
                "time": self.clock.now if self.clock else 0.0,
                "plugin": item.source_plugin,
                "event_id": item.event_id,
                "target_id": target.target_id,
                "at_all": at_all,
                "effective_start": effective_start,
                "success": res.success,
            }
        )
        return res


@pytest.fixture
async def dispatcher_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
):
    from shared.config.service import ConfigService

    monkeypatch.setattr(ConfigService, "_instance", ConfigService())
    db_file = tmp_path / "dispatcher_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    await initialize_push_database(engine, db_file, Model.metadata, pytestconfig)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _get_session():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(channel_state_mod, "get_session", _get_session)
    monkeypatch.setattr(queue_store_mod, "get_session", _get_session)
    monkeypatch.setattr(dispatcher_mod, "get_session", _get_session)
    monkeypatch.setattr(rate_limiter_mod, "get_session", _get_session)

    vclock = _VirtualClock(start=100.0)
    limiter = TargetRateLimiter(clock=vclock, sleep=vclock.sleep)
    now_dt = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    ch_svc = ChannelAvailabilityService(clock=lambda: now_dt)
    await ch_svc.record_process_startup()
    await ch_svc.record_channel_connected(CHANNEL_ONEBOT)
    await ch_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ)

    store = PushQueueStore()
    dispatcher = PushDispatcher(
        store=store, rate_limiter=limiter, channel_service=ch_svc
    )
    ch_svc.register_disconnect_callback(dispatcher.on_channel_disconnected)

    try:
        yield store, dispatcher, limiter, ch_svc, vclock
    finally:
        await engine.dispose()


async def test_missing_publication_uses_observation_for_queue_and_dispatch(
    dispatcher_env,
) -> None:
    store, dispatcher, _, _, clock = dispatcher_env
    start = datetime(2026, 12, 18, 6, tzinfo=timezone.utc)
    middle = start + timedelta(minutes=5)
    late = start + timedelta(minutes=10)
    handler = _FakeHandler(active_groups={"100": {"10001"}}, clock=clock)
    dispatcher.register_handler("dynamic_monitor", handler)

    # 缺发布时间的记录与第二早的动态同时，ID 较大，两个排序方向均需跨页。
    ids = {}
    for name, published, observed in [
        ("known", middle, late),
        ("undated", None, middle),
        ("late", late, late),
        ("early", start, late),
    ]:
        out = await store.enqueue(
            PushEnqueueRequest(
                platform="bilibili",
                source_plugin="dynamic_monitor",
                event_type=EVENT_TYPE_DYNAMIC,
                source_key="100",
                event_id=name,
                event_time=published,
                event_time_reliable=published is not None,
                observed_at=observed,
                enqueue_reason=REASON_OFFLINE_BACKLOG,
                targets=[PlannedTarget("group", "10001")],
            )
        )
        ids[name] = out.item_id

    expected = ["early", "known", "undated", "late"]
    for ascending in (True, False):
        actual = []
        for page in (1, 2):
            rows, total = await store.list_items(
                page=page, page_size=2, order_asc=ascending
            )
            assert total == 4
            actual.extend(row.event_id for row in rows)
        assert actual == (expected if ascending else expected[::-1])
    rows, total = await store.list_items(start_time=middle, end_time=middle)
    assert total == 2
    assert [row.event_id for row in rows] == ["known", "undated"]

    selected = [ids[name] for name in reversed(expected)]
    release = await dispatcher.release_items(
        selected, actor="admin", interval_seconds=1
    )
    assert release.batch_id is not None
    await clock.drive_until(dispatcher.wait_for_batch(release.batch_id), timeout=10)
    assert release.accepted_ids == selected[::-1]
    assert [result.item_id for result in release.results] == selected
    assert [entry["event_id"] for entry in handler.sent_log] == expected


async def test_cross_plugin_rate_limit_and_independent_groups(dispatcher_env) -> None:
    """Bilibili + X interleaved on Group 1 enforce 15s gap; Group 2 sends independently."""
    store, dispatcher, limiter, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # Enqueue 1 Bilibili dynamic (14:00) for G1+G2 and 1 X tweet (14:05) for G1+G2.
    bili_out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dyn1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
            ],
        )
    )
    x_out = await store.enqueue(
        PushEnqueueRequest(
            platform="x",
            source_plugin="x_monitor",
            event_type=EVENT_TYPE_TWEET,
            source_key="alice",
            event_id="tw1",
            event_time=base + timedelta(minutes=5),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
            ],
        )
    )

    bili_handler = _FakeHandler(active_groups={"100": {"10001", "10002"}}, clock=vclock)
    x_handler = _FakeHandler(active_groups={"alice": {"10001", "10002"}}, clock=vclock)
    dispatcher.register_handler("dynamic_monitor", bili_handler)
    dispatcher.register_handler("x_monitor", x_handler)

    # Submit out of order [x, bili] -> dispatcher MUST order oldest event_time first!
    release = await dispatcher.release_items(
        [x_out.item_id, bili_out.item_id],
        actor="admin",
        interval_seconds=15,
    )
    assert release.batch_id is not None
    assert release.accepted_ids == [bili_out.item_id, x_out.item_id]

    # 等两个接收人都完成首条再推进模拟时钟，SQLite 写入耗时不代表经过了 15 秒。
    await vclock.wait_for_sleepers(2)
    await vclock.drive_until(dispatcher.wait_for_batch(release.batch_id))

    all_logs = sorted(
        bili_handler.sent_log + x_handler.sent_log,
        key=lambda e: (e["target_id"], e["time"]),
    )
    g1_logs = [e for e in all_logs if e["target_id"] == "10001"]
    g2_logs = [e for e in all_logs if e["target_id"] == "10002"]

    assert [e["event_id"] for e in g1_logs] == ["dyn1", "tw1"]
    assert g1_logs[0]["time"] == 100.0
    assert g1_logs[1]["time"] - g1_logs[0]["time"] >= 15.0
    # Group 2 sent dyn1 at t=100.0 independently without waiting for Group 1!
    assert g2_logs[0]["time"] == 100.0
    assert g2_logs[1]["time"] - g2_logs[0]["time"] >= 15.0
    # Manual release defaults to at_all=False.
    assert all(e["at_all"] is False for e in all_logs)

    # Auto-push arriving 5s after manual send on G1 must STILL obey the 15s interval!
    vclock.now = g1_logs[1]["time"] + 5.0
    auto_sent_at: list[float] = []

    async def auto_push() -> None:
        async with limiter.acquire_slot(
            CHANNEL_ONEBOT,
            "group",
            "10001",
            mode="auto",
            interval_seconds=15,
            auto_rate_limit_enabled=False,
        ) as lease:
            auto_sent_at.append(vclock.now)
            lease.mark_sent()

    auto_task = asyncio.create_task(auto_push())
    await vclock.drive_until(auto_task)
    assert auto_sent_at[0] - g1_logs[1]["time"] >= 15.0


@pytest.mark.parametrize("automatic_gap", [1, 15])
async def test_auto_push_gets_priority_over_queued_manual_items(
    dispatcher_env, automatic_gap
) -> None:
    """When manual items wait on a target, an arriving auto-push goes next before manual."""
    _, _, limiter, _, vclock = dispatcher_env
    order: list[tuple[str, float]] = []

    async def run_send(label: str, mode: str) -> None:
        async with limiter.acquire_slot(
            CHANNEL_ONEBOT,
            "group",
            "10001",
            mode=mode,  # type: ignore[arg-type]
            interval_seconds=automatic_gap if mode == "auto" else 15,
            auto_rate_limit_enabled=True,
        ) as lease:
            order.append((label, vclock.now))
            lease.mark_sent()

    # First manual sends immediately at t=100; second manual enters wait for t=115.
    await run_send("manual-1", "manual")
    t_manual_2 = asyncio.create_task(run_send("manual-2", "manual"))
    await asyncio.sleep(0)
    # While manual-2 is sleeping (holding busy), manual-3 and auto-1 queue up.
    t_manual_3 = asyncio.create_task(run_send("manual-3", "manual"))
    await asyncio.sleep(0)
    t_auto_1 = asyncio.create_task(run_send("auto-1", "auto"))
    await asyncio.sleep(0)

    await vclock.drive_until(asyncio.gather(t_manual_2, t_manual_3, t_auto_1))

    labels = [label for label, _ in order]
    assert labels == ["manual-1", "manual-2", "auto-1", "manual-3"]
    for prev, curr in zip(order, order[1:]):
        assert curr[1] - prev[1] >= 15.0


async def test_subscription_filtering_and_no_resend_confirmed_or_new_targets(
    dispatcher_env,
) -> None:
    """A already sent, B pending, C added later -> sends ONLY to B; if B unsubscribes -> skips B."""
    store, dispatcher, _, _, vclock = dispatcher_env
    t = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="dyn_sub",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group", target_id="A", status=TARGET_STATUS_SENT
                ),
                PlannedTarget(
                    target_type="group", target_id="B", status=TARGET_STATUS_PENDING
                ),
            ],
        )
    )
    # Current subscriptions: A, B, and newly added C.
    handler = _FakeHandler(active_groups={"200": {"A", "B", "C"}}, clock=vclock)
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await vclock.drive_until(
        dispatcher.release_items(
            [out.item_id], actor="admin", interval_seconds=15, wait_for_completion=True
        )
    )
    assert res.batch_status == BATCH_STATUS_COMPLETED
    assert [e["target_id"] for e in handler.sent_log] == ["B"]

    # Second scenario: B unsubscribes before release -> B is NOT sent and marked unsubscribed.
    out2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="dyn_unsub",
            event_time=t + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group", target_id="A", status=TARGET_STATUS_SENT
                ),
                PlannedTarget(
                    target_type="group", target_id="B", status=TARGET_STATUS_PENDING
                ),
            ],
        )
    )
    handler.active_groups["200"] = {"A", "C"}  # B removed!
    handler.sent_log.clear()

    await vclock.drive_until(
        dispatcher.release_items(
            [out2.item_id], actor="admin", interval_seconds=15, wait_for_completion=True
        )
    )
    assert handler.sent_log == []
    item2 = await store.get_item(out2.item_id)
    assert item2 is not None
    assert item2.status == QUEUE_STATUS_COMPLETED
    by_tid = {tg.target_id: tg for tg in item2.targets}
    assert by_tid["A"].status == TARGET_STATUS_SENT
    assert by_tid["B"].status == TARGET_STATUS_UNSUBSCRIBED


async def test_concurrent_duplicate_release_and_abort_then_restart(
    dispatcher_env,
) -> None:
    """Concurrent release commits once; aborting 3-item batch keeps unfinished items pending after restart."""
    store, dispatcher, _, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    ids: list[int] = []
    for idx in range(3):
        out = await store.enqueue(
            PushEnqueueRequest(
                platform="bilibili",
                source_plugin="dynamic_monitor",
                event_type=EVENT_TYPE_DYNAMIC,
                source_key="300",
                event_id=f"dyn_{idx}",
                event_time=base + timedelta(minutes=idx),
                enqueue_reason=REASON_OFFLINE_BACKLOG,
                targets=[PlannedTarget(target_type="group", target_id="10001")],
            )
        )
        ids.append(out.item_id)

    handler = _FakeHandler(active_groups={"300": {"10001"}}, clock=vclock)
    dispatcher.register_handler("dynamic_monitor", handler)

    # Launch two concurrent release requests for the exact same 3 items!
    r1, r2 = await asyncio.gather(
        dispatcher.release_items(ids, actor="admin1", interval_seconds=15),
        dispatcher.release_items(ids, actor="admin2", interval_seconds=15),
    )
    # Exactly one request wins the items; the other gets conflicts and no batch.
    winners = [r for r in (r1, r2) if r.accepted_ids]
    losers = [r for r in (r1, r2) if not r.accepted_ids]
    assert len(winners) == 1
    assert len(losers) == 1
    assert all(item.status == "conflict" for item in losers[0].results)

    batch_id = winners[0].batch_id
    assert batch_id is not None

    # Wait until dyn_0 finishes and dyn_1 enters the 15s rate-limit sleep -> abort batch!
    await vclock.wait_for_sleepers(1)
    assert [e["event_id"] for e in handler.sent_log] == ["dyn_0"]

    aborted_batch = await dispatcher.abort_batch(batch_id, actor="admin1")
    assert aborted_batch is not None
    assert aborted_batch.status == BATCH_STATUS_ABORTED

    # Only dyn_0 was sent; dyn_1 and dyn_2 are back in pending!
    assert [e["event_id"] for e in handler.sent_log] == ["dyn_0"]
    assert await store.count_pending() == 2

    # Simulate process restart -> dyn_1 and dyn_2 STILL remain pending for admin decision.
    await store.recover_interrupted_items()
    assert await store.count_pending() == 2
    item0 = await store.get_item(ids[0])
    item1 = await store.get_item(ids[1])
    item2 = await store.get_item(ids[2])
    assert item0 is not None and item0.status == QUEUE_STATUS_COMPLETED
    assert item1 is not None and item1.status == QUEUE_STATUS_PENDING
    assert item2 is not None and item2.status == QUEUE_STATUS_PENDING


async def test_at_all_prefix_drop_preserves_part_resume_and_terminal_rejection(
    dispatcher_env,
) -> None:
    """Dropping @all shifts part_progress cleanly without skipping parts; terminal error ends retry."""
    store, dispatcher, _, _, vclock = dispatcher_env
    t = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # Official target had part 0 (@all fallback) sent before offline; 2 parts remain.
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="400",
            event_id="dyn_parts",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            at_all_configured=True,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_G1",
                    status=TARGET_STATUS_PENDING,
                    part_progress=1,
                    total_parts=3,
                    had_at_all_prefix=True,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_REJECTED",
                    status=TARGET_STATUS_PENDING,
                ),
            ],
        )
    )

    seen_starts: dict[str, int] = {}

    async def custom_send(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        seen_starts[target.target_id] = effective_start
        assert await can_send.before_part()
        assert can_send.take_permit()
        if target.target_id == "OPENID_REJECTED":
            await can_send.not_sent(attempted=True)
            return TargetSendResult(
                success=False,
                terminal_rejected=True,
                error="40054002 机器人被禁言",
            )
        await on_part_sent(1)
        assert await can_send.before_part()
        assert can_send.take_permit()
        await on_part_sent(2)
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    handler = _FakeHandler(
        active_groups={"400": {"OPENID_G1", "OPENID_REJECTED"}},
        clock=vclock,
        on_send=custom_send,
        official_parts=2,
    )
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await dispatcher.release_items(
        [out.item_id], actor="admin", at_all=False, interval_seconds=15
    )
    assert res.batch_id is not None
    await vclock.drive_until(dispatcher.wait_for_batch(res.batch_id))

    # Because part 0 (@all prefix) was already sent and manual release disables @all,
    # effective_start shifted from 1 -> 0 so main text (index 0 without prefix) is NOT skipped!
    assert seen_starts["OPENID_G1"] == 0
    item = await store.get_item(out.item_id)
    assert item is not None
    assert item.status == QUEUE_STATUS_COMPLETED
    assert item.last_outcome == "partial"
    by_tid = {tg.target_id: tg for tg in item.targets}
    assert by_tid["OPENID_G1"].status == TARGET_STATUS_SENT
    assert by_tid["OPENID_G1"].had_at_all_prefix is False
    assert by_tid["OPENID_G1"].part_progress == by_tid["OPENID_G1"].total_parts == 2
    assert by_tid["OPENID_REJECTED"].status == TARGET_STATUS_REJECTED
    assert "40054002" in (by_tid["OPENID_REJECTED"].last_error or "")

    # Direct unit test of resolve_effective_start & setting validators.
    dummy_t = PushQueueTarget(
        item_id=1,
        channel=CHANNEL_OFFICIAL_QQ,
        target_type="group",
        target_id="OPENID_X",
        part_progress=2,
        had_at_all_prefix=True,
    )
    assert resolve_effective_start(dummy_t, at_all=False) == (1, True)
    assert resolve_effective_start(dummy_t, at_all=True) == (2, False)

    assert validate_push_target_interval(15) == 15
    with pytest.raises(ValueError):
        validate_push_target_interval(0)
    with pytest.raises(ValueError):
        validate_push_target_interval(-5)
    assert validate_dynamic_online_push_timeout(0) == 0
    assert validate_dynamic_online_push_timeout(240) == 240
    with pytest.raises(ValueError):
        validate_dynamic_online_push_timeout(-1)


async def test_channel_disconnect_mid_batch_stops_only_offline_channel(
    dispatcher_env,
) -> None:
    """When Official QQ disconnects mid-batch, Official targets return to pending while OneBot finishes."""
    store, dispatcher, _, ch_svc, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="500",
            event_id="m1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="OPENID_OFF"),
            ],
        )
    )
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="500",
            event_id="m2",
            event_time=base + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="OPENID_OFF"),
            ],
        )
    )
    handler = _FakeHandler(active_groups={"500": {"10001", "OPENID_OFF"}}, clock=vclock)
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await dispatcher.release_items(
        [o1.item_id, o2.item_id], actor="admin", interval_seconds=15
    )
    assert res.batch_id is not None
    # Both targets finish m1 and enter 15s rate-limit sleep for m2 -> Official QQ disconnects!
    await vclock.wait_for_sleepers(2)

    await ch_svc.record_channel_disconnected(CHANNEL_OFFICIAL_QQ, still_connected=False)
    await vclock.drive_until(dispatcher.wait_for_batch(res.batch_id))

    item1 = await store.get_item(o1.item_id)
    item2 = await store.get_item(o2.item_id)
    assert item1 is not None and item1.status == QUEUE_STATUS_COMPLETED
    assert item2 is not None and item2.status == QUEUE_STATUS_PENDING
    by_tid2 = {tg.target_id: tg for tg in item2.targets}
    assert by_tid2["10001"].status == TARGET_STATUS_SENT
    assert by_tid2["OPENID_OFF"].status in (TARGET_STATUS_PENDING, TARGET_STATUS_FAILED)


async def test_rate_limiter_cancel_after_ready_and_abort_does_not_deadlock(
    dispatcher_env,
) -> None:
    """Simultaneous turn handoff, abort event, and cancellation must still release state.busy."""
    _, _, limiter, _, _ = dispatcher_env
    key = (CHANNEL_ONEBOT, "group", "90001")
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    abort_ev = asyncio.Event()

    async def holder() -> None:
        async with limiter.acquire_slot(*key, mode="manual", interval_seconds=15):
            holder_entered.set()
            await release_holder.wait()

    async def waiter() -> None:
        async with limiter.acquire_slot(
            *key,
            mode="manual",
            interval_seconds=15,
            abort_events=(abort_ev,),
        ):
            pass

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()
    t_waiter = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Trigger turn grant (holder exits -> ready.set()), abort_ev, and task cancel together.
    abort_ev.set()
    release_holder.set()
    await t_holder
    t_waiter.cancel()
    with pytest.raises((asyncio.CancelledError, DispatchAbortedError)):
        await t_waiter

    # A subsequent waiter must acquire the slot immediately without deadlocking!
    acquired = False

    async def next_waiter() -> None:
        nonlocal acquired
        async with limiter.acquire_slot(*key, mode="auto", interval_seconds=15):
            acquired = True

    await asyncio.wait_for(next_waiter(), timeout=1.0)
    assert acquired is True


async def test_batch_progress_updates_incrementally_before_batch_completes(
    dispatcher_env,
) -> None:
    """Completed items finalize and increment PushBatch counters while later items wait."""
    store, dispatcher, _, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="600",
            event_id="inc_1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="600",
            event_id="inc_2",
            event_time=base + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    handler = _FakeHandler(active_groups={"600": {"10001"}}, clock=vclock)
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await dispatcher.release_items(
        [o1.item_id, o2.item_id], actor="admin", interval_seconds=15
    )
    assert res.batch_id is not None

    # Pause while inc_2 is waiting in its 15s rate-limit window.
    await vclock.wait_for_sleepers(1)

    running_batch = await dispatcher.get_batch(res.batch_id)
    assert running_batch is not None
    assert running_batch.status == BATCH_STATUS_RUNNING
    assert running_batch.completed_items == 1
    item1_mid = await store.get_item(o1.item_id)
    assert item1_mid is not None and item1_mid.status == QUEUE_STATUS_COMPLETED

    await vclock.drive_until(dispatcher.wait_for_batch(res.batch_id))
    done_batch = await dispatcher.get_batch(res.batch_id)
    assert done_batch is not None
    assert done_batch.status == BATCH_STATUS_COMPLETED
    assert done_batch.completed_items == 2


async def test_prepare_and_expired_validation_run_outside_rate_limit_slot(
    dispatcher_env,
) -> None:
    """Expired items skip without waiting, and slow prepare_message does not block auto-pushes."""
    store, dispatcher, limiter, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # Part 1: valid item followed by expired item on same target -> 0s wait for expired item.
    o_valid = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="700",
            event_id="ok_1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    o_exp = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="700",
            event_id="exp_2",
            event_time=base + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    async def validate_fn(item: PushQueueItem) -> ReleaseValidationResult:
        if item.event_id == "exp_2":
            return ReleaseValidationResult(status="expired", reason="已失效")
        return ReleaseValidationResult(status="valid")

    start_time = vclock.now
    handler = _FakeHandler(
        active_groups={"700": {"10001"}},
        clock=vclock,
        validation_fn=validate_fn,
    )
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await vclock.drive_until(
        dispatcher.release_items(
            [o_valid.item_id, o_exp.item_id],
            actor="admin",
            interval_seconds=15,
            wait_for_completion=True,
        )
    )
    assert res.batch_id is not None
    # Clock did NOT advance by 15s for the expired item!
    assert vclock.now == start_time
    exp_item = await store.get_item(o_exp.item_id)
    assert exp_item is not None and exp_item.status == QUEUE_STATUS_EXPIRED

    # Part 2: slow prepare_message must NOT hold the target rate-limit slot.
    prep_entered = asyncio.Event()
    prep_release = asyncio.Event()

    async def slow_prepare(item: PushQueueItem, *, at_all: bool) -> PreparedPushMessage:
        prep_entered.set()
        await prep_release.wait()
        return PreparedPushMessage(
            payload={"event_id": item.event_id, "at_all": at_all},
            total_parts_by_channel={CHANNEL_ONEBOT: 1},
        )

    o_slow = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="701",
            event_id="slow_3",
            event_time=base + timedelta(minutes=2),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    slow_handler = _FakeHandler(
        active_groups={"701": {"10002"}},
        clock=vclock,
        prepare_fn=slow_prepare,
    )
    dispatcher.register_handler("dynamic_monitor", slow_handler)

    slow_res = await dispatcher.release_items(
        [o_slow.item_id], actor="admin", interval_seconds=15
    )
    assert slow_res.batch_id is not None
    await asyncio.wait_for(prep_entered.wait(), timeout=2.0)

    # Auto-push on the exact same target 10002 must acquire immediately while prepare blocks!
    auto_acquired = False

    async def auto_push_during_prepare() -> None:
        nonlocal auto_acquired
        async with limiter.acquire_slot(
            CHANNEL_ONEBOT,
            "group",
            "10002",
            mode="auto",
            interval_seconds=15,
            auto_rate_limit_enabled=False,
        ) as lease:
            auto_acquired = True
            lease.mark_sent()

    await asyncio.wait_for(auto_push_during_prepare(), timeout=1.0)
    assert auto_acquired is True

    prep_release.set()
    await vclock.drive_until(dispatcher.wait_for_batch(slow_res.batch_id))
    slow_item = await store.get_item(o_slow.item_id)
    assert slow_item is not None and slow_item.status == QUEUE_STATUS_COMPLETED


async def test_externally_expired_queued_item_is_skipped_when_mark_sending_fails(
    dispatcher_env,
) -> None:
    """排队中项若被外部置为 expired，mark_sending 返回 False 时不得继续准备或发送。"""
    store, dispatcher, _, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="800",
            event_id="q_first",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="800",
            event_id="q_second_expired",
            event_time=base + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    first_sending = asyncio.Event()
    resume_first = asyncio.Event()

    async def on_send(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        assert await can_send.before_part()
        assert can_send.take_permit()
        if item.event_id == "q_first":
            first_sending.set()
            await resume_first.wait()
        await on_part_sent(1)
        return TargetSendResult(success=True, part_progress=1, total_parts=1)

    handler = _FakeHandler(
        active_groups={"800": {"10001"}}, clock=vclock, on_send=on_send
    )
    dispatcher.register_handler("dynamic_monitor", handler)

    res = await dispatcher.release_items(
        [o1.item_id, o2.item_id], actor="admin", interval_seconds=15
    )
    assert res.batch_id is not None
    await asyncio.wait_for(first_sending.wait(), timeout=2.0)

    # Externally expire item 2 while it is still queued behind item 1.
    assert await store.expire_item(o2.item_id, reason="直播已结束") is True
    resume_first.set()
    await vclock.drive_until(dispatcher.wait_for_batch(res.batch_id))

    assert [e["event_id"] for e in handler.sent_log] == ["q_first"]
    assert (await store.get_item(o1.item_id)).targets[0].status == TARGET_STATUS_SENT
    item2 = await store.get_item(o2.item_id)
    assert item2 is not None and item2.status == QUEUE_STATUS_EXPIRED


async def test_at_all_prefix_transitions_never_duplicate_or_skip_parts(
    dispatcher_env,
) -> None:
    """不同 @全体 状态切换下，分段续传不得重复发送 Part 0，也不得跳过正文。"""
    store, dispatcher, _, _, vclock = dispatcher_env
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # Case A: stale had_at_all_prefix=True with part_progress=0; Release #1 (at_all=False)
    # sends Part 0 and fails Part 1 -> Release #2 (at_all=False) MUST resume at 1, not 0!
    o_a = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="810",
            event_id="prefix_a",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_A",
                    part_progress=0,
                    had_at_all_prefix=True,
                )
            ],
        )
    )
    attempts_a: list[tuple[int, bool]] = []

    async def send_a(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        attempts_a.append((effective_start, at_all))
        assert await can_send.before_part()
        assert can_send.take_permit()
        if len(attempts_a) == 1:
            await on_part_sent(1)
            assert await can_send.before_part()
            assert can_send.take_permit()
            await can_send.not_sent(attempted=True)
            return TargetSendResult(success=False, part_progress=1, error="part 1 fail")
        await on_part_sent(2)
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"810": {"OPENID_A"}},
            clock=vclock,
            on_send=send_a,
            official_parts=2,
        ),
    )
    await vclock.drive_until(
        dispatcher.release_items(
            [o_a.item_id], actor="admin", at_all=False, wait_for_completion=True
        )
    )
    mid_a = await store.get_item(o_a.item_id)
    assert mid_a is not None and mid_a.targets[0].had_at_all_prefix is False
    assert mid_a.targets[0].part_progress == 1
    assert mid_a.targets[0].status == TARGET_STATUS_FAILED

    # Case B: mid-resume with at_all=True on target that sent Part 0 WITHOUT @all
    # must NOT inject @all mid-message and must resume at effective_start=1!
    await vclock.drive_until(
        dispatcher.release_items(
            [o_a.item_id], actor="admin", at_all=True, wait_for_completion=True
        )
    )
    assert attempts_a == [(0, False), (1, False)]
    assert (await store.get_item(o_a.item_id)).targets[0].status == TARGET_STATUS_SENT

    # Case C: fresh target (part_progress=0, had_at_all_prefix=False) released with at_all=True
    # fails after Part 0 (@all) -> persists had_at_all_prefix=True so retry with at_all=False
    # shifts effective_start to 0 (no skipped main text).
    o_c = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="811",
            event_id="prefix_c",
            event_time=base + timedelta(minutes=1),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_C",
                    part_progress=0,
                    had_at_all_prefix=False,
                )
            ],
        )
    )
    attempts_c: list[tuple[int, bool]] = []

    async def send_c(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        attempts_c.append((effective_start, at_all))
        assert await can_send.before_part()
        assert can_send.take_permit()
        await on_part_sent(1)
        assert await can_send.before_part()
        assert can_send.take_permit()
        if len(attempts_c) == 1:
            await can_send.not_sent(attempted=True)
            return TargetSendResult(success=False, part_progress=1, error="part 1 fail")
        await on_part_sent(2)
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"811": {"OPENID_C"}},
            clock=vclock,
            on_send=send_c,
            official_parts=2,
        ),
    )
    await vclock.drive_until(
        dispatcher.release_items(
            [o_c.item_id], actor="admin", at_all=True, wait_for_completion=True
        )
    )
    mid_c = await store.get_item(o_c.item_id)
    assert mid_c is not None and mid_c.targets[0].had_at_all_prefix is True
    assert mid_c.targets[0].status == TARGET_STATUS_FAILED
    assert mid_c.targets[0].part_progress == 1 and mid_c.targets[0].total_parts == 3
    await vclock.drive_until(
        dispatcher.release_items(
            [o_c.item_id], actor="admin", at_all=False, wait_for_completion=True
        )
    )
    assert attempts_c == [(0, True), (0, False)]
    final_c = (await store.get_item(o_c.item_id)).targets[0]
    assert final_c.status == TARGET_STATUS_SENT and not final_c.had_at_all_prefix
    assert final_c.part_progress == final_c.total_parts == 2


async def test_prepared_media_degradation_persisted_on_queue_item(
    dispatcher_env,
) -> None:
    """prepare_message 返回降级媒体状态与说明时，应持久化回 PushQueueItem。"""
    store, dispatcher, _, _, vclock = dispatcher_env
    o = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="820",
            event_id="deg_1",
            event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    async def degraded_prepare(item, *, at_all):
        return PreparedPushMessage(
            payload={"event_id": item.event_id},
            media_status="degraded",
            media_note="截图超时，已降级为纯文本",
            total_parts_by_channel={CHANNEL_ONEBOT: 1},
        )

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"820": {"10001"}},
            clock=vclock,
            prepare_fn=degraded_prepare,
        ),
    )
    await vclock.drive_until(
        dispatcher.release_items([o.item_id], actor="admin", wait_for_completion=True)
    )
    updated = await store.get_item(o.item_id)
    assert updated is not None
    assert updated.media_status == "degraded"
    assert updated.media_note == "截图超时，已降级为纯文本"


@pytest.mark.parametrize("timeout", [False, True])
async def test_failed_at_all_false_resume_preserves_had_at_all_prefix_on_zero_progress(
    dispatcher_env, timeout
) -> None:
    """had_at_all_prefix=True 目标以 at_all=False 续发且未推进任何分段时，不得覆写 had_at_all_prefix=False。"""
    store, dispatcher, _, _, vclock = dispatcher_env
    o = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="830",
            event_id="atall_keep_1",
            event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_KEEP",
                    part_progress=2,
                    total_parts=3,
                    had_at_all_prefix=True,
                )
            ],
        )
    )
    attempts: list[int] = []

    async def send_fn(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        attempts.append(effective_start)
        assert await can_send.before_part()
        if len(attempts) != 1 or timeout:
            assert can_send.take_permit()
        if len(attempts) == 1:
            if timeout:
                raise TimeoutError("等待回执超时")
            await can_send.not_sent()
            return TargetSendResult(
                success=False, error="连接失败，尚未提交", actually_attempted=False
            )
        await on_part_sent(2)
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"830": {"OPENID_KEEP"}},
            clock=vclock,
            on_send=send_fn,
            official_parts=2,
        ),
    )
    await vclock.drive_until(
        dispatcher.release_items(
            [o.item_id], actor="admin", at_all=False, wait_for_completion=True
        )
    )
    mid = await store.get_item(o.item_id)
    assert mid is not None
    assert mid.targets[0].part_progress == 2
    assert mid.targets[0].had_at_all_prefix is True
    if timeout:
        assert mid.targets[0].status == TARGET_STATUS_UNCERTAIN
        assert not (await dispatcher.release_items([o.item_id])).accepted_ids
    else:
        # The reservation was explicitly released without a submission.
        assert mid.targets[0].status == "pending"
        assert mid.targets[0].in_flight_part is None
        assert mid.targets[0].last_error is None

    await vclock.drive_until(
        dispatcher.release_items(
            [o.item_id],
            actor="admin",
            at_all=False,
            allow_uncertain=timeout,
            wait_for_completion=True,
        )
    )
    assert attempts == [1, 1]
    final = (await store.get_item(o.item_id)).targets[0]
    assert final.status == TARGET_STATUS_SENT and not final.had_at_all_prefix
    assert final.part_progress == final.total_parts == 2


async def test_channel_disconnect_mid_send_marks_item_aborted_and_shutdown_drains(
    dispatcher_env,
) -> None:
    """发送中通道离线应归类为 aborted；dispatcher.shutdown 应优雅中止运行中批次。"""
    store, dispatcher, _, channels, vclock = dispatcher_env
    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="831",
            event_id="mid_disc_1",
            event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    async def send_disconnect(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        await channels.record_channel_disconnected(CHANNEL_ONEBOT)
        await dispatcher.on_channel_disconnected(CHANNEL_ONEBOT)
        assert can_send() is False
        return TargetSendResult(success=False, error="推送已取消")

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"831": {"10001"}}, clock=vclock, on_send=send_disconnect
        ),
    )
    res1 = await vclock.drive_until(
        dispatcher.release_items([o1.item_id], actor="admin", wait_for_completion=True)
    )
    batch1 = await dispatcher.get_batch(res1.batch_id)
    assert batch1 is not None and batch1.aborted_items == 1 and batch1.failed_items == 0

    # Reconnect and test graceful shutdown drain while second item is waiting on interval.
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="831",
            event_id="mid_disc_2",
            event_time=datetime(2026, 12, 18, 6, 5, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    o3 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="831",
            event_id="mid_disc_3",
            event_time=datetime(2026, 12, 18, 6, 6, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"831": {"10002"}}, clock=vclock),
    )
    res2 = await dispatcher.release_items(
        [o2.item_id, o3.item_id],
        actor="admin",
        interval_seconds=60,
        wait_for_completion=False,
    )
    await vclock.wait_for_sleepers()
    assert (await store.get_item(o2.item_id)).targets[0].status == TARGET_STATUS_SENT
    await dispatcher.shutdown(timeout=2.0)
    batch2 = await dispatcher.get_batch(res2.batch_id)
    assert batch2 is not None and batch2.status == BATCH_STATUS_ABORTED
    rem = await store.get_item(o3.item_id)
    assert rem is not None and rem.status == QUEUE_STATUS_PENDING


async def test_batch_abort_skips_externally_expired_item_and_cancel_updates_counters(
    dispatcher_env,
) -> None:
    """外部已失效的排队项在批次离线中止时不得被篡改目标或重复记账；强行取消批次须补齐计数。"""
    store, dispatcher, _, channels, vclock = dispatcher_env
    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="840",
            event_id="own_batch_1",
            event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="840",
            event_id="own_batch_2",
            event_time=datetime(2026, 12, 18, 6, 1, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    async def send_and_expire_o2(
        item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        assert await can_send.before_part()
        assert can_send.take_permit()
        await store.expire_item(o2.item_id, reason="外部失效")
        await channels.record_channel_disconnected(CHANNEL_ONEBOT)
        await dispatcher.on_channel_disconnected(CHANNEL_ONEBOT)
        await on_part_sent(1)
        return TargetSendResult(success=True, part_progress=1, total_parts=1)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"840": {"10001"}},
            clock=vclock,
            on_send=send_and_expire_o2,
        ),
    )
    res1 = await vclock.drive_until(
        dispatcher.release_items(
            [o1.item_id, o2.item_id], actor="admin", wait_for_completion=True
        )
    )
    # o2 must remain untouched (target still pending, only the single expire record, no bogus release record).
    item2 = await store.get_item(o2.item_id)
    assert item2 is not None and item2.targets[0].status == "pending"
    from sqlalchemy import select as sa_select

    from shared.db.models import PushDeliveryRecord

    async with dispatcher_mod.get_session() as db:
        recs = list(
            (
                await db.scalars(
                    sa_select(PushDeliveryRecord).where(
                        PushDeliveryRecord.queue_item_id == o2.item_id
                    )
                )
            ).all()
        )
    assert [r.action for r in recs] == ["expire"]
    b1 = await dispatcher.get_batch(res1.batch_id)
    assert b1 is not None and b1.completed_items == 1 and b1.failed_items == 1

    # Force-cancelling a hung send via shutdown(timeout=0.05) must tally all unfinished items.
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    o3 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="840",
            event_id="cancel_cnt_1",
            event_time=datetime(2026, 12, 18, 6, 2, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    o4 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="840",
            event_id="cancel_cnt_2",
            event_time=datetime(2026, 12, 18, 6, 3, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    entered = asyncio.Event()

    async def hung_send(*_args, can_send, **_kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        entered.set()
        await asyncio.Future()

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"840": {"10002"}},
            clock=vclock,
            on_send=hung_send,
        ),
    )
    res2 = await dispatcher.release_items(
        [o3.item_id, o4.item_id], actor="admin", wait_for_completion=False
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await dispatcher.shutdown(timeout=0.05)
    b2 = await dispatcher.get_batch(res2.batch_id)
    assert b2 is not None and b2.status == BATCH_STATUS_ABORTED
    assert b2.completed_items + b2.failed_items + b2.aborted_items == 2


@pytest.mark.asyncio
async def test_round5_stale_part_progress_and_lost_ownership_cancel_accounting(
    dispatcher_env,
) -> None:
    """Round-5 regressions:
    1) Stale batch calling on_part_sent after external expire+reopen cannot corrupt new target progress.
    2) Cancelled batch counts unfinalized item_lost_ownership items in PushBatch totals.
    """
    store, dispatcher, _, channels, vclock = dispatcher_env
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    await channels.record_channel_connected(CHANNEL_OFFICIAL_QQ)

    # 1. A late receipt only advances the expired cycle, never the reopened one.
    o_stale = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="850",
            event_id="r5_stale_prog",
            event_time=datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="OPENID_R5")],
        )
    )
    entered_stale = asyncio.Event()
    proceed_stale = asyncio.Event()

    async def stale_send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        entered_stale.set()
        await proceed_stale.wait()
        await on_part_sent(1)
        return TargetSendResult(
            success=False, part_progress=1, total_parts=2, error="superseded"
        )

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"850": {"OPENID_R5"}},
            clock=vclock,
            on_send=stale_send,
            official_parts=2,
        ),
    )
    res_s = await dispatcher.release_items(
        [o_stale.item_id], actor="admin", wait_for_completion=False
    )
    await asyncio.wait_for(entered_stale.wait(), timeout=2.0)
    assert await store.expire_item(o_stale.item_id, reason="superseded") is True
    next_cycle = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="850",
            event_id="r5_stale_prog",
            event_time=datetime(2026, 12, 18, 7, 1, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="OPENID_R5")],
        ),
        reopen_terminal=True,
    )
    proceed_stale.set()
    await dispatcher.wait_for_batch(res_s.batch_id)
    assert next_cycle.item_id != o_stale.item_id
    stale = await store.get_item(o_stale.item_id)
    assert stale.status == QUEUE_STATUS_EXPIRED
    assert stale.targets[0].part_progress == 1 and stale.targets[0].total_parts == 2
    reopened = await store.get_item(next_cycle.item_id)
    assert reopened is not None and reopened.status == QUEUE_STATUS_PENDING
    assert reopened.targets[0].part_progress == 0

    # 2. Unfinalized item_lost_ownership on shutdown cancel still tallies into PushBatch counters.
    o0 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="851",
            event_id="r5_lost_0",
            event_time=datetime(2026, 12, 18, 7, 2, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10002")],
        )
    )
    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="851",
            event_id="r5_lost_1",
            event_time=datetime(2026, 12, 18, 7, 3, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
            ],
        )
    )
    hung_o0 = asyncio.Event()

    async def send_block_o0(
        item, prepared, target, *, can_send, on_part_sent, **kwargs
    ):
        if not await can_send.before_part() or not can_send.take_permit():
            return TargetSendResult(success=False, actually_attempted=False)
        if item.id == o0.item_id:
            await store.expire_item(o1.item_id, reason="external")
            hung_o0.set()
            await asyncio.Future()
        await on_part_sent(1)
        return TargetSendResult(success=True, part_progress=1, total_parts=1)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"851": {"10001", "10002"}},
            clock=vclock,
            on_send=send_block_o0,
        ),
    )
    res_l = await dispatcher.release_items(
        [o0.item_id, o1.item_id], actor="admin", wait_for_completion=False
    )
    await asyncio.wait_for(hung_o0.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    await dispatcher.shutdown(timeout=0.05)
    b_l = await dispatcher.get_batch(res_l.batch_id)
    assert b_l is not None and b_l.status == BATCH_STATUS_ABORTED
    assert b_l.completed_items + b_l.failed_items + b_l.aborted_items == 2


@pytest.mark.parametrize(
    "change", ["unsubscribe", "expire", "replaced", "unverifiable"]
)
async def test_recheck_at_send(dispatcher_env, change):
    store, d, limiter, _, v = dispatcher_env
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dyn1",
            event_time=datetime(2026, 12, 18, 6, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "10001", mode="manual"
    ) as lease:
        lease.mark_sent()
    sent = []

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if (
            not can_send()
            or not await can_send.before_part()
            or not can_send.take_permit()
        ):
            return TargetSendResult(success=False, actually_attempted=False)
        sent.append((item.event_id, target.target_id))
        await on_part_sent(1)
        return TargetSendResult(success=True, part_progress=1)

    h = _FakeHandler(active_groups={"100": {"10001"}}, clock=v, on_send=send)
    d.register_handler("dynamic_monitor", h)
    r = await d.release_items([out.item_id], interval_seconds=15)
    await v.wait_for_sleepers()
    if change == "unsubscribe":
        h.active_groups["100"].clear()
    elif change in {"replaced", "unverifiable"}:

        async def changed(_item):
            return ReleaseValidationResult(
                status="expired" if change == "replaced" else "unverifiable"
            )

        h.validation_fn = changed
    else:
        assert await store.expire_item(out.item_id, reason="已下播")
    await v.drive_until(d.wait_for_batch(r.batch_id))
    assert sent == []

    item = await store.get_item(out.item_id)
    if change == "unsubscribe":
        assert item.targets[0].status == TARGET_STATUS_UNSUBSCRIBED
    assert item.status == (
        QUEUE_STATUS_PENDING if change == "unverifiable" else QUEUE_STATUS_EXPIRED
    )


@pytest.mark.parametrize("change", ["late", "reconnect", "unchanged"])
async def test_committed_scope_precedes_first_worker_read(
    dispatcher_env, monkeypatch, change
):
    store, d, _, channels, clock = dispatcher_env

    def plan(gid):
        return PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type="dynamic",
            source_key="100",
            event_id="400",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", gid)],
        )

    out = await store.enqueue(plan("10001"))
    h = _FakeHandler(active_groups={"100": {"10001", "OPENID_B"}}, clock=clock)
    d.register_handler("dynamic_monitor", h)
    entered, resume = asyncio.Event(), asyncio.Event()
    read = store.get_item

    async def delayed(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await read(*args, **kwargs)

    monkeypatch.setattr(store, "get_item", delayed)
    result = await d.release_items(
        [out.item_id], command_id="click", expected_versions={out.item_id: 1}
    )
    await asyncio.wait_for(entered.wait(), 2)
    try:
        again = await d.release_items(
            [out.item_id], command_id="click", expected_versions={out.item_id: 1}
        )
        assert again.batch_id == result.batch_id
        with pytest.raises(ValueError):
            await d.release_items(
                [out.item_id], command_id="click", expected_versions={out.item_id: 2}
            )
        if change == "late":
            await store.enqueue(plan("OPENID_B"))
        elif change == "reconnect":
            await channels.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
            await channels.record_channel_connected(CHANNEL_ONEBOT)
    finally:
        resume.set()
    await clock.drive_until(d.wait_for_batch(result.batch_id))
    assert [r["target_id"] for r in h.sent_log] == (
        [] if change == "reconnect" else ["10001"]
    )
    assert (await read(out.item_id)).status == (
        "completed" if change == "unchanged" else "pending"
    )


@pytest.mark.parametrize("change", ["normal", "unsubscribe", "expire", "timeout"])
async def test_protocol_part_reservations(dispatcher_env, monkeypatch, change):
    from types import SimpleNamespace

    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    from shared.adapter import outbound
    from shared.notify.delivery import DeliveryCancelledError

    store, d, _, _, clock = dispatcher_env
    sent = []
    sent_at = []

    async def bot_send(**kwargs):
        sent.append(kwargs["message"][0].type)
        sent_at.append(clock.now)
        if change == "unsubscribe":
            h.active_groups["100"].clear()
        elif change == "expire":
            await store.expire_item(out.item_id, reason="superseded")
        elif change == "timeout":
            raise TimeoutError()
        return {"id": "sent"}

    monkeypatch.setattr(
        outbound,
        "iter_official_bots",
        lambda: [SimpleNamespace(send_to_group=bot_send)],
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        try:
            await outbound.send_group(
                target.target_id,
                Message("hello") + MessageSegment.image(b"image"),
                can_send=can_send,
                on_part_sent=on_part_sent,
            )
        except DeliveryCancelledError:
            return TargetSendResult(success=False, error="cancel")
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    h = _FakeHandler(
        active_groups={"100": {"OPENID_B"}}, clock=clock, on_send=send, official_parts=2
    )
    d.register_handler("dynamic_monitor", h)
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type="dynamic",
            source_key="100",
            event_id="400",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "OPENID_B")],
        )
    )
    await clock.drive_until(d.release_items([out.item_id], wait_for_completion=True))
    assert sent == (["text", "file_image"] if change == "normal" else ["text"])
    assert sent_at == ([100, 115] if change == "normal" else [100])
    if change == "normal":
        target = (await store.get_item(out.item_id)).targets[0]
        assert target.status == TARGET_STATUS_SENT
        assert target.part_progress == target.total_parts == 2
    if change == "timeout":
        row = await store.get_item(out.item_id)
        assert row.targets[0].status == "uncertain"
        assert not (await d.release_items([out.item_id])).accepted_ids


async def test_auto_plan_in_cursor_transaction(dispatcher_env):
    store, d, _, _, clock = dispatcher_env
    h = _FakeHandler(active_groups={"100": {"10001", "OPENID_B"}}, clock=clock)
    d.register_handler("dynamic_monitor", h)
    req = PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type="dynamic",
        source_key="100",
        event_id="401",
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", "10001"), PlannedTarget("group", "OPENID_B")],
    )
    with pytest.raises(RuntimeError):
        async with dispatcher_mod.get_session() as session, session.begin():
            await stage_collected(
                d, req, session=session, auto_targets={("group", "10001")}
            )
            raise RuntimeError("cursor rollback")
    assert await store.count_pending() == 0
    async with dispatcher_mod.get_session() as session, session.begin():
        staged = await stage_collected(
            d, req, session=session, auto_targets={("group", "10001")}
        )
    assert await store.count_pending() == 1
    assert not h.sent_log
    await d.start_auto(staged)
    assert [r["target_id"] for r in h.sent_log] == ["10001"]
    row = await store.get_item(staged.item_id)
    assert [t.status for t in row.targets] == ["sent", "pending"]
    assert await d.list_batches() == []
    assert (await d.list_records(trigger_mode="auto"))[1] == 1


async def test_old_attempt_cannot_reset_new_owner_or_rewind_progress(dispatcher_env):
    store, d, _, channels, _ = dispatcher_env
    item = await store.enqueue(
        PushEnqueueRequest(
            platform="x",
            source_plugin="x_monitor",
            event_type="tweet",
            source_key="100",
            event_id="31",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "10001")],
        )
    )

    async def claim():
        from shared.db.models import PushBatch

        async with d.session() as db, db.begin():
            batch = PushBatch(total_items=1)
            db.add(batch)
            await db.flush()
            assert (
                await store.claim_for_release(
                    [item.item_id], batch_id=batch.id, session=db, allow_uncertain=True
                )
            )[0]
            return batch.id

    first = await claim()
    await store.update_target_progress(
        item.item_id, "group", "10001", batch_id=first, part_progress=3
    )
    await store.update_target_progress(
        item.item_id, "group", "10001", batch_id=first, part_progress=1
    )
    t = (await store.get_item(item.item_id)).targets[0]
    assert t.part_progress == 3
    epoch = channels.get_state(CHANNEL_ONEBOT).epoch
    assert await store.reserve_part(first, t.id, 3, epoch)
    await store.finalize_item_after_attempt(item.item_id, batch_id=first)
    second = await claim()
    assert await store.reserve_part(second, t.id, 3, epoch)
    await store.mark_target_outcome(
        item.item_id, "group", "10001", batch_id=first, status="failed"
    )
    fresh = (await store.get_item(item.item_id)).targets[0]
    assert fresh.owner_batch_id == second and fresh.in_flight_part == 3


def _part_request(event_id, group="10001"):
    return PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="100",
        event_id=event_id,
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", group)],
    )


@pytest.mark.parametrize(
    "receipts,progress,status",
    [
        ("none", 0, TARGET_STATUS_FAILED),
        ("first_only", 1, TARGET_STATUS_FAILED),
        ("last_in_flight", 1, TARGET_STATUS_UNCERTAIN),
    ],
)
async def test_aggregate_success_cannot_replace_final_receipt(
    dispatcher_env, receipts, progress, status
):
    store, dispatcher, _, _, clock = dispatcher_env

    async def send(*args, can_send, on_part_sent, **kwargs):
        if receipts != "none":
            assert await can_send.before_part()
            assert can_send.take_permit()
            await on_part_sent(1)
        if receipts == "last_in_flight":
            assert await can_send.before_part()
            assert can_send.take_permit()
        # A buggy handler reports success even though the final receipt is absent.
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    handler = _FakeHandler(
        active_groups={"100": {"OPENID_B"}}, on_send=send, official_parts=2
    )
    dispatcher.register_handler("dynamic_monitor", handler)
    out = await store.enqueue(_part_request("401", "OPENID_B"))
    await clock.drive_until(
        dispatcher.release_items([out.item_id], wait_for_completion=True)
    )
    assert [entry["success"] for entry in handler.sent_log] == [True]
    item = await store.get_item(out.item_id)
    assert item.status == QUEUE_STATUS_PENDING
    target = item.targets[0]
    assert target.status == status and target.part_progress == progress
    assert target.sent_at is None and target.in_flight_part is None
    if status == TARGET_STATUS_UNCERTAIN:
        assert not (await dispatcher.release_items([out.item_id])).accepted_ids


@pytest.mark.parametrize("mode,gap", [("manual", 15), ("limited", 15), ("free", 0)])
async def test_part_intervals_include_explicit_rejections(dispatcher_env, mode, gap):
    store, d, limiter, _, clock = dispatcher_env
    starts = []

    async def send(*args, can_send, on_part_sent, **kwargs):
        for index in range(3):
            assert await can_send.before_part()
            assert can_send.take_permit()
            starts.append(clock.now)
            clock.now += 2  # Receipt latency overlaps the interval between submissions.
            if index == 0:
                await can_send.not_sent(attempted=True)
            else:
                await on_part_sent(index)
        return TargetSendResult(success=True, part_progress=2, total_parts=2)

    async def prepare(*args, **kwargs):
        return PreparedPushMessage(
            payload={}, total_parts_by_channel={CHANNEL_ONEBOT: 2}
        )

    d.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {"10001"}}, on_send=send, prepare_fn=prepare
        ),
    )
    request = _part_request("401")
    if mode == "manual":
        out = await store.enqueue(request)
        await clock.drive_until(
            d.release_items(
                [out.item_id], interval_seconds=15, wait_for_completion=True
            )
        )
    else:
        async with d.session() as db, db.begin():
            out = await stage_collected(
                d,
                request,
                session=db,
                auto_targets={("group", "10001")},
                interval_seconds=15,
                auto_rate_limit_enabled=mode == "limited",
            )
        await clock.drive_until(d.start_auto(out))
    span = max(2, gap)
    assert starts == [100, 100 + span, 100 + span * 2]
    assert limiter.last_sent_at(CHANNEL_ONEBOT, "group", "010001") == starts[-1]
    assert (await store.get_item(out.item_id)).status == QUEUE_STATUS_COMPLETED


@pytest.mark.parametrize(
    "mode,elapsed,expected_gap", [("manual", 4, 11), ("manual", 18, 0), ("auto", 4, 3)]
)
async def test_restart_uses_only_remaining_wait(
    dispatcher_env, mode, elapsed, expected_gap
):
    _, d, _, _, _ = dispatcher_env
    now = datetime(2026, 12, 18, 6, tzinfo=timezone.utc)
    key = CHANNEL_ONEBOT, "group", "010001"
    clock = _VirtualClock(100)
    limiter = TargetRateLimiter(clock=clock, sleep=clock.sleep, wall_clock=lambda: now)
    async with limiter.acquire_slot(
        *key, mode=mode, interval_seconds=15, session=d.session
    ) as slot:
        await slot.record_attempt()
    now += timedelta(seconds=elapsed)
    clock = _VirtualClock(10)
    limiter = TargetRateLimiter(clock=clock, sleep=clock.sleep, wall_clock=lambda: now)

    async def receive():
        async with limiter.acquire_slot(
            CHANNEL_ONEBOT,
            "group",
            "10001",
            mode="auto",
            interval_seconds=7,
            auto_rate_limit_enabled=mode == "auto",
            session=d.session,
        ):
            return clock.now

    assert await clock.drive_until(receive()) == 10 + expected_gap


async def test_abort_between_parts_keeps_other_groups_independent(dispatcher_env):
    store, d, _, _, clock = dispatcher_env
    d._network = asyncio.Semaphore(1)
    calls = []

    async def prepare(item, **kwargs):
        return PreparedPushMessage(
            payload={},
            total_parts_by_channel={CHANNEL_ONEBOT: 2 if item.event_id == "401" else 1},
        )

    async def send(item, *args, can_send, on_part_sent, **kwargs):
        for part in range(1, 3 if item.event_id == "401" else 2):
            if not await can_send.before_part() or not can_send.take_permit():
                return TargetSendResult(success=False, part_progress=part - 1)
            calls.append((item.event_id, clock.now))
            await on_part_sent(part)
        return TargetSendResult(success=True, part_progress=part, total_parts=part)

    handler = _FakeHandler(
        active_groups={"100": {"10001", "10002"}}, on_send=send, prepare_fn=prepare
    )
    d.register_handler("dynamic_monitor", handler)
    d.register_handler("x_monitor", handler)
    first = await store.enqueue(_part_request("401"))
    batch = await d.release_items([first.item_id], interval_seconds=15)
    await clock.wait_for_sleepers()
    # The group turn stays held during the interval. The single network slot must be free.
    second = _part_request("402")
    second.platform, second.source_plugin, second.event_type = (
        "x",
        "x_monitor",
        EVENT_TYPE_TWEET,
    )
    async with d.session() as db, db.begin():
        staged = await stage_collected(
            d, second, session=db, auto_targets={("group", "10001")}
        )
    auto = d.start_auto(staged)
    other = await store.enqueue(_part_request("403", "10002"))
    await asyncio.wait_for(
        d.release_items([other.item_id], wait_for_completion=True), 2
    )
    assert calls == [("401", 100), ("403", 100)]
    aborted = await asyncio.wait_for(d.abort_batch(batch.batch_id), 2)
    assert aborted.status == BATCH_STATUS_ABORTED
    await clock.drive_until(auto)
    assert calls[-1] == ("402", 115)
    assert (await store.get_item(staged.item_id)).status == QUEUE_STATUS_COMPLETED
    assert (await store.get_item(other.item_id)).status == QUEUE_STATUS_COMPLETED
    row = await store.get_item(first.item_id)
    assert row.status == QUEUE_STATUS_PENDING
    assert row.targets[0].part_progress == 1 and row.targets[0].in_flight_part is None


async def test_cancelled_expired_request_keeps_unknown_receipt(dispatcher_env):
    store, d, limiter, _, clock = dispatcher_env

    async def send(item, *args, can_send, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        await store.expire_item(item.id, reason="superseded")
        raise asyncio.CancelledError()

    d.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    out = await store.enqueue(_part_request("401"))
    batch = await d.release_items([out.item_id])
    await d.wait_for_batch(batch.batch_id)
    row = await store.get_item(out.item_id)
    target = row.targets[0]
    assert row.status == "expired" and target.status == "uncertain"
    assert target.owner_batch_id is None and target.in_flight_part is None
    assert limiter.last_sent_at(CHANNEL_ONEBOT, "group", "10001") == clock.now
    records, count = await d.list_records(trigger_mode="manual")
    assert count == 1 and "待核实" in records[0][0].reason
    assert not (await d.release_items([out.item_id], allow_uncertain=True)).accepted_ids


async def test_batches_release_prepared_payload_after_last_recipient(
    dispatcher_env, monkeypatch
):
    from shared.push.execution import BatchExecution

    store, d, _, _, clock = dispatcher_env
    prepared, released = [], []
    finish = BatchExecution._finish_item

    async def prepare(item, **kwargs):
        prepared.append(item.id)
        return PreparedPushMessage(
            payload={"image": "a" * 1024}, total_parts_by_channel={CHANNEL_ONEBOT: 1}
        )

    async def check(self, item_id):
        if item_id not in self.prepared:
            released.append(item_id)
        await finish(self, item_id)

    monkeypatch.setattr(BatchExecution, "_finish_item", check)
    h = _FakeHandler(active_groups={"100": {"10001", "10002"}}, prepare_fn=prepare)
    d.register_handler("dynamic_monitor", h)
    ids = []
    for n in range(6):
        req = _part_request(str(401 + n))
        req.targets.append(PlannedTarget("group", "10002"))
        ids.append((await store.enqueue(req)).item_id)
    await clock.drive_until(d.release_items(ids, wait_for_completion=True))
    assert len(h.sent_log) == 2 * len(ids)
    assert sorted(prepared) == sorted(released) == ids


async def test_unsubmitted_media_does_not_delay_next_message(dispatcher_env):
    store, d, limiter, _, clock = dispatcher_env

    async def upload(*args, can_send, **kwargs):
        can_send.track_requests()
        return TargetSendResult(success=False, error="上传失败")

    handler = _FakeHandler(
        active_groups={"100": {"10001"}}, on_send=upload, clock=clock
    )
    d.register_handler("dynamic_monitor", handler)
    out = await store.enqueue(_part_request("401"))
    await d.release_items([out.item_id], wait_for_completion=True)
    assert limiter.last_sent_at(CHANNEL_ONEBOT, "group", "10001") is None
    handler.on_send = None
    await clock.drive_until(d.release_items([out.item_id], wait_for_completion=True))
    assert [e["time"] for e in handler.sent_log] == [100, 100]
