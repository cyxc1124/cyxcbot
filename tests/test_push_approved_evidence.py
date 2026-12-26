"""The collector cannot issue a second approval from historical evidence."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from test_push_alias_evidence import setup
from test_push_dispatcher import dispatcher_env as dispatcher_env

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt
from shared.push import PlannedTarget


@pytest.mark.parametrize("approved", [True, False], ids=["active", "interrupted"])
@pytest.mark.parametrize(
    "evidence", ["same", "prefix", "body", "total", "incomplete", "whole", "unknown"]
)
async def test_historical_evidence_after_online_approval(
    dispatcher_env, approved, evidence
):
    store, req, run = await setup(dispatcher_env)
    _, dispatcher, _, _, clock = dispatcher_env
    gid = "OPENID_A"
    recipients = {("group", gid)}
    context = await dispatcher.begin_collection("dynamic_monitor", "100", [gid], [])
    original = PlannedTarget(
        "group", gid, part_progress=1, total_parts=2, plan_fingerprint="body:201"
    )
    req = replace(
        req,
        targets=[original],
        event_time=utcnow(),
        event_time_reliable=True,
        enqueue_reason="",
    )
    async with dispatcher.session() as db, db.begin():
        staged = await dispatcher.stage_event(
            req, session=db, collection=context, auto_targets=recipients
        )
    assert staged.batch_id
    if not approved:
        await store.recover_interrupted_items()

    incoming = {
        "same": original,
        "prefix": replace(original, had_at_all_prefix=True),
        "body": replace(original, plan_fingerprint="different"),
        "total": replace(original, total_parts=3),
        "incomplete": replace(original, status="sent", total_parts=None),
        "whole": replace(original, status="sent", part_progress=2),
        "unknown": replace(original, status="uncertain"),
    }[evidence]
    old = replace(
        req, targets=[incoming], imported_pending=True, enqueue_reason="offline_backlog"
    )
    async with dispatcher.session() as db, db.begin():
        duplicate = await dispatcher.stage_event(
            old, session=db, collection=context, auto_targets=recipients
        )
    assert duplicate.item_id == staged.item_id and not duplicate.batch_id
    if approved:
        await clock.drive_until(dispatcher.start_auto(staged))
    else:
        await run(staged.item_id)
    row = await store.get_item(staged.item_id)
    async with dispatcher.session() as db:
        facts = (
            await db.execute(select(PushAttempt.part_key, PushAttempt.status))
        ).all()
    assert facts == ([("body:1", "confirmed")] if evidence == "same" else [])
    assert row.targets[0].status == (
        "sent" if evidence in ("same", "whole") else "uncertain"
    )
