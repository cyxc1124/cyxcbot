"""Opt-in sustained load: .venv/bin/python -m pytest -q -s tests/push_pressure.py"""

import asyncio
import json
from bisect import bisect_left, bisect_right
from collections import Counter
from itertools import pairwise
from time import monotonic

import pytest
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from test_push_pressure import traffic as traffic

from shared.push.execution import BatchExecution, _PartGuard


def _progress(batch):
    return {
        "id": batch.batch_id,
        "channel": "qq" if batch.posts[0].startswith("OPENID_") else "onebot",
        "groups": len(batch.groups),
        "posts": len(batch.posts),
        "receipts": len(batch.receipts),
        "checks": batch.checks,
        "first_s": round(batch.times[0] - batch.started, 3),
        "last_s": round(batch.times[-1] - batch.started, 3),
        "max_gap_s": round(
            max((b - a for a, b in pairwise(batch.times)), default=0), 3
        ),
    }


def _fairness(traffic, batches, *, since):
    # A group competes only after reaching the network scheduler. Measuring
    # from enqueue would include unrelated approval, preparation and rate waits.
    submissions = {
        group: post
        for batch in traffic.batches
        for group, post in zip(batch.posts, batch.times, strict=True)
    }

    def no_progress(groups):
        events = []
        for group in groups:
            post = submissions[group]
            if post >= since:
                events.extend(((max(since, traffic.eligible[group]), 1), (post, -1)))
        waiting = 0
        last_progress = since
        max_gap = 0.0
        for at, delta in sorted(events, key=lambda event: (event[0], -event[1])):
            if delta < 0:
                max_gap = max(max_gap, at - last_progress)
                last_progress = at
            elif not waiting:
                last_progress = at
            waiting += delta
        assert waiting == 0
        return round(max_gap * 1000)

    # Search only the submissions inside this target's wait window.
    timeline = sorted((post, name) for name, post in submissions.items())
    times = [post for post, _ in timeline]

    def passed_by(group):
        joined = max(since, traffic.eligible[group])
        submitted = submissions[group]
        return sum(
            joined < traffic.eligible[other] <= post < submitted
            for post, other in timeline[
                bisect_right(times, joined) : bisect_left(times, submitted)
            ]
            if traffic.by_group[other] is not traffic.by_group[group]
        )

    metrics = {
        channel: no_progress(
            group
            for group in submissions
            if group.startswith("OPENID_") == (channel == "qq")
        )
        for channel in ("qq", "onebot")
    }
    per_batch = [
        {
            "id": batch.batch_id,
            "targets": len(batch.groups),
            "max_no_progress_ms": no_progress(batch.groups),
            "max_later_targets_ahead": max(map(passed_by, batch.groups)),
        }
        for batch in traffic.batches
    ]
    overtakes = [passed_by(batch.posts[0]) for batch in batches]
    return {
        "max_no_progress_ms": metrics,
        "batch_max_no_progress_ms": max(b["max_no_progress_ms"] for b in per_batch),
        "batch_max_later_targets_ahead": max(
            b["max_later_targets_ahead"] for b in per_batch
        ),
        "probe_max_wait_ms": max(no_progress(batch.groups) for batch in batches),
        "probe_max_later_targets_ahead": max(overtakes),
        "probe_total_later_targets_ahead": sum(overtakes),
        "per_batch": per_batch,
    }


@pytest.mark.parametrize(
    "channel,peer,at_all",
    [("qq", "onebot", False), ("onebot", "qq", False), ("onebot", "qq", True)],
)
async def test_sustained_submission_and_abort(
    traffic, monkeypatch, channel, peer, at_all
):
    # Timeouts are deadlock guards for the local run, not throughput targets.
    dispatcher = traffic.dispatcher
    times = _trace_submission(traffic, monkeypatch)
    writer = _trace_writer(dispatcher.store, monkeypatch)
    assert dispatcher._network._value == 16
    async with asyncio.timeout(90):
        head = await traffic.submit(channel, 96, at_all=at_all, hold=15)
        await head.full.wait()
        small = await traffic.submit(peer, 1, hold=1)
        await small.full.wait()
        other = await traffic.submit(peer, 96)
        await asyncio.gather(head.waiting.wait(), other.waiting.wait())
        await asyncio.sleep(1)
        assert len(head.posts) == 15 and len(small.posts) == 1 and not other.posts
        assert dispatcher._network.locked()
        start = monotonic()
        small.resume.set()
        head.resume.set()

        # Keep producing while older work drains, without waiting for prior batches.
        probes = [small]
        waves = []
        for _ in range(4):
            await asyncio.sleep(0.2)
            probes.append(await traffic.submit(channel, 1, at_all=at_all))
            await traffic.submit(peer, 16)
            await asyncio.sleep(0.2)
            probes.append(await traffic.submit(peer, 1))
            tail = await traffic.submit(channel, 16, at_all=at_all)
            waves.append(
                {
                    "elapsed_s": round(monotonic() - start, 3),
                    "posts": sum(len(b.posts) for b in traffic.batches) - 16,
                    "checks": sum(b.checks for b in traffic.batches),
                    "older_batches_pending": sum(
                        len(b.posts) < len(b.groups) for b in traffic.batches[:-1]
                    ),
                }
            )
        end = monotonic()
        await traffic.wait(*traffic.batches)
        elapsed = monotonic() - start
        sent = sum(len(b.posts) for b in traffic.batches)

        stopped = await traffic.submit(channel, 96, at_all=at_all, hold=4)
        await stopped.full.wait()
        requested = monotonic()
        async with asyncio.timeout(8):
            response = await dispatcher.abort_batch(
                stopped.batch_id, actor="admin", wait_for_completion=False
            )
        ack = monotonic()
        assert response.status == "running" and response.abort_requested
        assert ack - requested < 1
        submitted = stopped.posts.copy()
        assert 4 <= len(submitted) < len(stopped.groups)
        assert not set(submitted[:4]).intersection(stopped.receipts)

        # The peer must finish even while four submitted requests lack receipts.
        independent = await traffic.submit(peer, 2)
        await traffic.wait(independent)
        assert len(independent.receipts) == 2 and not stopped.resume.is_set()
        assert (await dispatcher.get_batch(stopped.batch_id)).status == "running"
        resumed = monotonic()
        stopped.resume.set()
        await traffic.wait(stopped)
        drained = monotonic()
        assert stopped.posts == submitted
    print(
        "PUSH_PRESSURE",
        json.dumps(
            {
                "channel": channel,
                "at_all": at_all,
                "ingress_s": round(end - start, 3),
                "peer_while_saturated_s": round(small.times[0] - small.started, 3),
                "checks": sum(b.checks for b in traffic.batches),
                "role_queries": sum(traffic.roles.values()),
                "mentions": sum(traffic.mentions.values()),
                "waves": waves,
                "posts_during_ingress": waves[-1]["posts"],
                "posts_after_resume": sent - 16,
                "resume_to_drain_s": round(elapsed, 3),
                "posts_per_s": round((sent - 16) / elapsed, 2),
                "abort_ack_s": round(ack - requested, 3),
                "drain_after_unblock_s": round(drained - resumed, 3),
                "submitted_at_abort_ack": len(submitted),
                "free_slots": dispatcher._network._value,
                "batches": [_progress(batch) for batch in traffic.batches],
                **_submission_metrics(traffic, times, writer),
            }
        ),
    )
    assert dispatcher._network._value == 16
    await traffic.verify(aborted=stopped)
    assert any(wave["older_batches_pending"] for wave in waves)
    assert waves[-1]["posts"] > waves[0]["posts"] > 0
    # Earlier probes must not be postponed until all later traffic has drained.
    assert max(p.last_receipt for p in probes[:-1]) < tail.times[-1]
    assert small.last_receipt < max(head.times[-1], other.times[-1])
    assert max(head.times[15], other.times[0]) < min(head.times[-1], other.times[-1])


def _trace_writer(store, monkeypatch):
    """Time the local SQLite FIFO through COMMIT, without adding SQL or timers."""
    lock = store._sqlite_writer
    acquire, release = lock.acquire, lock.release
    queue, held = [], []
    granted = 0.0

    async def enter():
        nonlocal granted
        start = monotonic()
        result = await acquire()
        granted = monotonic()
        queue.append(granted - start)
        return result

    def leave():
        held.append(monotonic() - granted)
        release()

    monkeypatch.setattr(lock, "acquire", enter)
    monkeypatch.setattr(lock, "release", leave)
    return queue, held


def _trace_submission(traffic, monkeypatch):
    """Record the actual critical path without inserting extra awaits or timers."""
    times = {}
    validate = BatchExecution._validate
    acquire = BatchExecution._acquire_network
    reserve = _PartGuard._reserve
    take = _PartGuard.take_permit

    async def checked(run, item, registration, target, **kwargs):
        # Count each recipient's requests, including coalesced checks. The
        # handler separately counts actual source calls, including preparation.
        if target is not None:
            row = times.setdefault(target.target_id, {})
            row["checks"] = row.get("checks", 0) + 1
        return await validate(run, item, registration, target, **kwargs)

    async def acquired(run, stack, target, revalidate):
        row = times.setdefault(target.target_id, {})
        result = await acquire(run, stack, target, revalidate)
        if result:
            row["grant"] = monotonic()
        return result

    async def reserved(guard):
        row = times[guard.target.target_id]
        row["begin_reserve"] = monotonic()
        result = await reserve(guard)
        row["reserved"] = monotonic()
        return result

    def consume(guard):
        result = take(guard)
        if result:
            times[guard.target.target_id]["permit"] = monotonic()
        return result

    monkeypatch.setattr(BatchExecution, "_validate", checked)
    monkeypatch.setattr(BatchExecution, "_acquire_network", acquired)
    monkeypatch.setattr(_PartGuard, "_reserve", reserved)
    monkeypatch.setattr(_PartGuard, "take_permit", consume)
    return times


def _latency_ms(samples):
    values = sorted(samples)
    assert values and values[0] >= 0
    return {
        "count": len(values),
        "p95": round(1000 * values[(95 * len(values) - 1) // 100], 3),
        "p99": round(1000 * values[(99 * len(values) - 1) // 100], 3),
        "max": round(1000 * values[-1], 3),
    }


def _submission_metrics(traffic, times, writer):
    queue, held = writer
    assert len(queue) == len(held)
    rows = []
    stages = ["wait_for_grant", "before_reserve", "reserve", "final_check", "handoff"]
    for batch in traffic.batches:
        for group, sent in zip(batch.posts, batch.times, strict=True):
            row = times[group]
            points = [
                traffic.eligible[group],
                row["grant"],
                row["begin_reserve"],
                row["reserved"],
                row["permit"],
                sent,
            ]
            assert points == sorted(points)
            durations = dict(
                zip(
                    stages,
                    (round((b - a) * 1000, 2) for a, b in pairwise(points)),
                    strict=True,
                )
            )
            rows.append(
                {
                    "batch": batch.batch_id,
                    "ms": durations,
                    "total_ms": round((sent - points[0]) * 1000, 2),
                }
            )
    assert len(rows) == sum("permit" in row for row in times.values())
    checks = {
        group: times.get(group, {}).get("checks", 0) for group in traffic.by_group
    }
    source_calls = sum(batch.checks for batch in traffic.batches)
    return {
        "startup_wait_ms": _latency_ms(
            batch.times[0] - batch.started for batch in traffic.batches
        ),
        "release_to_eligible_ms": _latency_ms(
            min(traffic.eligible[g] for g in batch.posts) - batch.started
            for batch in traffic.batches
        ),
        "sqlite_writer_queue_ms": _latency_ms(queue),
        "sqlite_writer_hold_ms": _latency_ms(held),
        "source_calls": source_calls,
        "source_calls_per_target": round(source_calls / len(checks), 3),
        "target_check_histogram": dict(sorted(Counter(checks.values()).items())),
        "target_checks": checks,
        "stage_max_ms": {k: max(r["ms"][k] for r in rows) for k in stages},
        "slowest_target": max(rows, key=lambda row: row["total_ms"]),
    }


async def test_continuous_mixed_five_minutes(traffic, monkeypatch):
    """Keep both protocols busy across a full lease and several polling cycles."""
    times = _trace_submission(traffic, monkeypatch)
    writer = _trace_writer(traffic.dispatcher.store, monkeypatch)
    duration, sample = 300, 10
    start = monotonic()
    large, probes = [], []
    cap, max_outstanding = 192, 0
    wave_size = 16 + 16 + 1
    async with asyncio.timeout(duration + 90):
        while monotonic() - start < duration:
            # Bound fixture memory and outstanding work, not the number of
            # batches that can complete. Continue producing before draining.
            outstanding = sum(len(b.groups) - len(b.receipts) for b in traffic.batches)
            if outstanding + wave_size > cap:
                await asyncio.sleep(0.05)
                continue
            max_outstanding = max(max_outstanding, outstanding + wave_size)
            wave = len(large) // 2
            try:
                large.append(await traffic.submit("qq", 16))
                large.append(await traffic.submit("onebot", 16, at_all=wave % 2 == 0))
                probes.append(await traffic.submit("onebot" if wave % 2 else "qq", 1))
            except Exception:
                print(
                    "PUSH_INGRESS_FAILED",
                    json.dumps({"wave": wave, "outstanding": outstanding}),
                )
                raise
        end = monotonic()
        await traffic.wait(*traffic.batches)
        drained = monotonic()
    series = {"qq": [0] * (duration // sample), "onebot": [0] * (duration // sample)}
    for batch in traffic.batches:
        channel = "qq" if next(iter(batch.groups)).startswith("OPENID_") else "onebot"
        for t in batch.times:
            if 0 <= t - start < duration:
                series[channel][int((t - start) // sample)] += 1
    delays = sorted(batch.times[0] - batch.started for batch in probes if batch.times)
    await traffic.verify()
    fairness = _fairness(traffic, probes, since=start)
    print(
        "PUSH_MINUTE",
        json.dumps(
            {
                "ingress_s": round(end - start, 3),
                "drain_s": round(drained - end, 3),
                "sample_s": sample,
                "by_protocol": series,
                **fairness,
                **_submission_metrics(traffic, times, writer),
                "batches": len(traffic.batches),
                "posts_in_window": sum(map(sum, series.values())),
                "posts_per_s": round(sum(map(sum, series.values())) / duration, 2),
                "max_reserved_outstanding": max_outstanding,
                "ingress_failures": 0,
                "posts_total": sum(len(b.posts) for b in traffic.batches),
                "target_total": sum(len(b.groups) for b in traffic.batches),
                "probes": len(probes),
                "probe_p95_ms": round(delays[(95 * len(delays) - 1) // 100] * 1000),
                "probe_max_ms": round(max(delays) * 1000),
                "max_between_posts_ms": round(
                    max((y - x for b in large for x, y in pairwise(b.times)), default=0)
                    * 1000
                ),
                "free_slots": traffic.dispatcher._network._value,
            }
        ),
        flush=True,
    )
    assert all(min(samples) > 0 for samples in series.values())
    assert len(delays) == len(probes) and len(delays) >= 2
    # The producer caps unfinished work at 192. A probe must make progress
    # within one sampling window and before an entire later queue overtakes it.
    assert max(fairness["max_no_progress_ms"].values()) < sample * 1000
    assert fairness["batch_max_no_progress_ms"] < sample * 1000
    assert fairness["probe_max_wait_ms"] < sample * 1000
    assert fairness["batch_max_later_targets_ahead"] < cap
    assert fairness["probe_max_later_targets_ahead"] < cap
    assert max_outstanding <= cap
    assert traffic.dispatcher._network._value == 16


@pytest.mark.parametrize(
    "bulk,peer,delay",
    [("qq", "onebot", 0.015), ("qq", "onebot", 0.085), ("onebot", "qq", 0.085)],
)
async def test_slow_batch_competes_for_last_slot(traffic, bulk, peer, delay):
    dispatcher = traffic.dispatcher
    async with asyncio.timeout(25):
        held = await traffic.submit("qq", 8, hold=8)
        extra = await traffic.submit("onebot", 7, hold=7)
        await extra.full.wait()
        await held.full.wait()
        post = traffic._post
        older = await traffic.enqueue(bulk, 10, hold=1)
        probe = await traffic.enqueue(peer, 1)

        async def steady(group):
            if group not in probe.groups:
                await asyncio.sleep(0.09)
            await post(group)

        traffic._post = steady
        older.batch_id = (await dispatcher.release_items([older.item_id])).batch_id
        await older.full.wait()
        recheck = traffic.handler.validate_before_release
        recheck_finished = 0.0

        async def slower(item):
            nonlocal recheck_finished
            if item.id == probe.item_id and probe.waiting.is_set():
                await asyncio.sleep(delay)
                recheck_finished = monotonic()
            return await recheck(item)

        traffic.handler.validate_before_release = slower
        probe.batch_id = (await dispatcher.release_items([probe.item_id])).batch_id
        await asyncio.gather(older.waiting.wait(), probe.waiting.wait())
        start = monotonic()
        older.resume.set()
        later = []
        for _ in range(4):
            await asyncio.sleep(0.32)
            later.append(await traffic.submit(bulk, 5))
        await traffic.wait(probe, older, *later)
        assert not held.receipts
        held.resume.set()
        extra.resume.set()
        await traffic.wait(held, extra)
    await traffic.verify()
    targets_ahead = sum(t < probe.times[0] for batch in later for t in batch.times)
    metrics = _fairness(traffic, [probe], since=start)
    print(
        "PUSH_LAST_SLOT",
        json.dumps(
            {
                "bulk": bulk,
                "peer": peer,
                "recheck_ms": round(delay * 1000),
                "later_targets_ahead": targets_ahead,
                "eligible_to_first_ms": metrics["probe_max_wait_ms"],
                "recheck_to_first_ms": round(
                    (probe.times[0] - recheck_finished) * 1000
                ),
                "max_no_progress_ms": metrics["max_no_progress_ms"],
            }
        ),
    )
    assert recheck_finished > start
    assert targets_ahead <= 4
    assert metrics["probe_max_wait_ms"] < 2000
    assert dispatcher._network._value == 16
