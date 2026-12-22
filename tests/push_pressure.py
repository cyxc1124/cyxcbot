"""Opt-in sustained load: .venv/bin/python -m pytest -q -s tests/push_pressure.py"""

import asyncio
import json
from itertools import pairwise
from time import monotonic

import pytest
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api
from test_push_pressure import traffic as traffic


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


@pytest.mark.parametrize(
    "channel,peer,at_all",
    [("qq", "onebot", False), ("onebot", "qq", False), ("onebot", "qq", True)],
)
async def test_sustained_submission_and_abort(traffic, channel, peer, at_all):
    # Timeouts are deadlock guards for the local run, not throughput targets.
    dispatcher = traffic.dispatcher
    assert dispatcher._network._value == 16
    async with asyncio.timeout(90):
        head = await traffic.submit(channel, 96, at_all=at_all, hold=16)
        await head.full.wait()
        small = await traffic.submit(peer, 1)
        other = await traffic.submit(peer, 96)
        await asyncio.gather(
            head.waiting.wait(), small.waiting.wait(), other.waiting.wait()
        )
        await asyncio.sleep(1)
        assert len(head.posts) == 16 and not small.posts and not other.posts
        assert dispatcher._network.locked()
        start = monotonic()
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
            response = await _api(
                traffic.env, f"batches/{stopped.batch_id}/abort", {}, status=202
            )
        ack = monotonic()
        assert response["batch"]["execution_phase"] == "stopping"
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
                "probe_first_after_resume_s": round(small.times[0] - start, 3),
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
    assert max(head.times[16], other.times[0]) < min(head.times[-1], other.times[-1])


async def test_continuous_mixed_minute(traffic):
    """Keep both protocols busy across a full lease and several polling cycles."""
    duration, sample = 60, 10
    start = monotonic()
    large, probes = [], []
    async with asyncio.timeout(duration + 90):
        while monotonic() - start < duration:
            # Bound fixture memory and outstanding work, not the number of
            # batches that can complete. Continue producing before draining.
            outstanding = sum(len(b.groups) - len(b.receipts) for b in traffic.batches)
            if outstanding >= 192:
                await asyncio.sleep(0.05)
                continue
            wave = len(large) // 2
            large.append(await traffic.submit("qq", 16))
            large.append(await traffic.submit("onebot", 16, at_all=wave % 2 == 0))
            probes.append(await traffic.submit("onebot" if wave % 2 else "qq", 1))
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
    print(
        "PUSH_MINUTE",
        json.dumps(
            {
                "ingress_s": round(end - start, 3),
                "drain_s": round(drained - end, 3),
                "sample_s": sample,
                "by_protocol": series,
                "batches": len(traffic.batches),
                "posts_in_window": sum(map(sum, series.values())),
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
    assert any(
        p.last_receipt < b.times[-1] for p, b in zip(probes, large[::2], strict=True)
    )
    assert traffic.dispatcher._network._value == 16
    await traffic.verify()
