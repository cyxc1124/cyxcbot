from dataclasses import replace

import pytest
from sqlalchemy import select
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_maintenance import claim, request

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt
from shared.push import PlannedTarget, queue_store
from shared.push.subscriptions import capture_subscriptions, update_subscriptions


async def setup(env, gid="OPENID_A"):
    store, dispatcher, _, _, clock = env
    handler = _FakeHandler(active_groups={"100": {gid}}, clock=clock, official_parts=2)
    dispatcher.register_handler("dynamic_monitor", handler)
    async with queue_store.get_session() as db, db.begin():
        await update_subscriptions(
            db, "dynamic_monitor", "100", {("group", gid)}, fresh=True
        )
        scope = await capture_subscriptions(
            "dynamic_monitor", "100", [gid], [], session=db
        )
    assert scope[f"group:{gid}"]
    req = replace(
        request("201", gid), payload={"text": "two parts"}, subscription_scope=scope
    )

    async def run(item):
        before = (await store.get_item(item)).targets[0]
        await clock.drive_until(
            dispatcher.release_items(
                [item], actor="admin", at_all=False, wait_for_completion=True
            )
        )
        async with queue_store.get_session() as db:
            facts = (
                await db.execute(
                    select(PushAttempt.part_key, PushAttempt.status).order_by(
                        PushAttempt.id
                    )
                )
            ).all()
        return before, [k for k, s in facts if s == "confirmed"]

    return store, req, run


@pytest.mark.parametrize(
    "seq", ["base", "together", "reversed", "stale_first", "progress_first"]
)
async def test_prefix(dispatcher_env, seq):
    store, req, run = await setup(dispatcher_env)
    a = PlannedTarget(
        "group", "OPENID_A", part_progress=1, total_parts=2, plan_fingerprint="body:201"
    )
    b = replace(a, part_progress=0, had_at_all_prefix=True, total_parts=None)
    rows = dict(
        base=[[a]],
        together=[[a, b]],
        reversed=[[b, a]],
        stale_first=[[b], [a]],
        progress_first=[[a], [b]],
    )[seq]
    for pair in rows:
        item = (await store.enqueue(replace(req, targets=pair))).item_id
    _, parts = await run(item)
    assert parts == ["body:1"]


@pytest.mark.parametrize("stage", ["same", "separate", "approved", "recovered"])
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "incomplete",
        "conflicting_offset",
        "conflicting_total",
        "layout",
        "uncertain",
    ],
)
async def test_admission(dispatcher_env, stage, case):
    store, req, run = await setup(dispatcher_env)
    a = PlannedTarget(
        "group", "OPENID_A", part_progress=1, total_parts=2, plan_fingerprint="body:201"
    )
    b = replace(a, status="sent", part_progress=2, sent_at=utcnow())
    if case == "incomplete":
        b = replace(b, total_parts=None, part_progress=1)
    elif case == "conflicting_offset":
        b = replace(a, plan_fingerprint="digest2")
    elif case == "conflicting_total":
        b = replace(a, total_parts=3)
    elif case == "layout":
        b = replace(a, had_at_all_prefix=True)
    elif case == "uncertain":
        b = replace(a, status="uncertain")
    if stage != "same":
        item = (await store.enqueue(replace(req, targets=[a]))).item_id
    if stage in ("approved", "recovered"):
        await claim(queue_store.get_session, store, [item])
        if stage == "recovered":
            await store.recover_interrupted_items()
    item = (
        await store.enqueue(replace(req, targets=[a, b] if stage == "same" else [b]))
    ).item_id
    if stage == "approved":
        await store.recover_interrupted_items()
    before, parts = await run(item)
    assert not parts and before.status == ("sent" if case == "success" else "uncertain")
