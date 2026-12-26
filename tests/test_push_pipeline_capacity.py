"""Bound the number of active recipients while preserving cross-channel progress."""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from time import monotonic

from sqlalchemy import select
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api
from test_push_pressure import Batch
from test_push_pressure import traffic as traffic

from shared.db.models import PushAttempt, PushQueueTarget
from shared.push import CHANNEL_OFFICIAL_QQ
from shared.push.execution import BatchExecution


async def until(predicate):
    while not predicate():
        await asyncio.sleep(0.001)


async def test_one_item_bounds_512_recipient_pipelines(traffic, monkeypatch):
    run = traffic.dispatcher
    before = set(asyncio.all_tasks())
    prepare = traffic.handler.prepare_message
    entered, hold = asyncio.Event(), asyncio.Event()
    original = BatchExecution._pipeline
    started = set()

    async def preparation(item, *, at_all):
        entered.set()
        await hold.wait()
        return await prepare(item, at_all=at_all)

    async def count(run, work):
        started.add(asyncio.current_task())
        await original(run, work)

    monkeypatch.setattr(traffic.handler, "prepare_message", preparation)
    monkeypatch.setattr(BatchExecution, "_pipeline", count)
    batch = await traffic.enqueue("onebot", 512)
    item = await run.store.get_item(batch.item_id)

    async with asyncio.timeout(30):
        response = await _api(
            traffic.env,
            "queue/release",
            {"items": [{"id": item.id, "version": item.version}]},
        )
        batch.batch_id = response["batch"]["id"]
        assert response["accepted_ids"] == [item.id]
        await entered.wait()
        await until(lambda: len(started) == 32)
        current_tasks = asyncio.all_tasks() - before
        active = len([entry for entry in started if not entry.done()])
        assert active == 32
        assert len(current_tasks) < 150
        row = await run.store.get_item(item.id)
        assert all(
            t.owner_batch_id == batch.batch_id and t.in_flight_part is None
            for t in row.targets
        )
        assert not batch.posts and run._network._value == 16
        stop_started = monotonic()
        await _api(traffic.env, f"batches/{batch.batch_id}/abort", {}, status=202)
        await traffic.wait(batch)
        row = await run.store.get_item(item.id)
        assert row.status == "pending"
        assert all(
            t.owner_batch_id is None and t.in_flight_part is None for t in row.targets
        )
        assert len([entry for entry in started if not entry.done()]) == 0
        print(
            "EAGER_RECIPIENT_QUEUE",
            json.dumps(
                {
                    "accepted_items": len(response["accepted_ids"]),
                    "targets": len(row.targets),
                    "pending_pipelines": active,
                    "asyncio_tasks_added": len(current_tasks),
                    "transport_slots_in_use": 16 - run._network._value,
                    "posts": len(batch.posts),
                    "abort_to_settlement_ms": round(
                        (monotonic() - stop_started) * 1000
                    ),
                    "item_status": row.status,
                }
            ),
        )


async def test_mixed_batch_releases_network_between_qq_segments(traffic, monkeypatch):
    run = traffic.dispatcher
    validate = traffic.handler.validate_before_release
    prepare = traffic.handler.prepare_message
    recipients = {"22001", "OPENID_22002"}
    traffic.handler.active_groups["100"].update(recipients)
    request = replace(_claim_request(*recipients), event_id="0")
    item = (await run.store.enqueue(request)).item_id
    mixed = Batch(recipients, True, 0, item)
    traffic.batches.append(mixed)
    traffic.by_group.update(dict.fromkeys(recipients, mixed))
    source_checks = []

    async def preparation(item, *, at_all):
        result = await prepare(item, at_all=at_all)
        if item.id == mixed.item_id:
            return replace(
                result, at_all_prefix_channels=frozenset({CHANNEL_OFFICIAL_QQ})
            )
        return result

    async def validation(item):
        if item.id == mixed.item_id:
            source_checks.append(monotonic())
        return await validate(item)

    monkeypatch.setattr(traffic.handler, "prepare_message", preparation)
    monkeypatch.setattr(traffic.handler, "validate_before_release", validation)
    async with asyncio.timeout(12):
        mixed.batch_id = (
            await run.release_items([mixed.item_id], at_all=True, interval_seconds=1)
        ).batch_id
        await until(lambda: Counter(mixed.receipts) == {"22001": 1, "OPENID_22002": 1})
        await until(lambda: run._network._value == 16)
        p = await traffic.submit("onebot", 8)
        await traffic.wait(p)
        assert len(p.posts) == len(p.receipts) == 8
        assert Counter(mixed.posts) == {"22001": 1, "OPENID_22002": 1}
        await traffic.wait(mixed)

    qq_times = [
        at for group, at in zip(mixed.posts, mixed.times) if group == "OPENID_22002"
    ]
    assert len(qq_times) == 2 and qq_times[1] - qq_times[0] >= 2.99
    assert all(qq_times[0] < posted < qq_times[1] for posted in p.times)
    assert Counter(mixed.receipts) == {"22001": 1, "OPENID_22002": 2}
    async with run.session() as db:
        attempts = (
            await db.execute(
                select(
                    PushQueueTarget.target_id, PushAttempt.part_key, PushAttempt.status
                )
                .join(PushAttempt, PushAttempt.target_pk == PushQueueTarget.id)
                .where(PushAttempt.batch_id == mixed.batch_id)
            )
        ).all()
    assert {tuple(row) for row in attempts} == {
        ("22001", "body:0", "confirmed"),
        ("OPENID_22002", "prefix", "confirmed"),
        ("OPENID_22002", "body:0", "confirmed"),
    }
    assert run._network._value == 16
    print(
        "MIXED_SEGMENT_CAPACITY",
        json.dumps(
            {
                "onebot_posts_between_official_segments": len(p.posts),
                "official_segment_interval_ms": round(
                    1000 * (qq_times[1] - qq_times[0])
                ),
                "later_onebot_first_post_ms": round(1000 * (p.times[0] - p.started)),
                "later_onebot_last_receipt_ms": round(
                    1000 * (p.last_receipt - p.started)
                ),
                "source_checks": len(source_checks),
                "confirmed_receipts": len(attempts),
                "free_slots": run._network._value,
            }
        ),
    )
