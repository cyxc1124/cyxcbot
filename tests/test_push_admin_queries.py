"""Regression coverage for queue and delivery history reads."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _selection

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDecision, PushDeliveryRecord
from shared.push import (
    EVENT_TYPE_PINNED,
    DeliveryRecordInput,
    build_request_from_legacy_live_entry,
)
from shared.push.types import TargetRecordSnapshot


async def _legacy_record(store, request, *, item_id=None):
    return await store.record_delivery(
        DeliveryRecordInput(
            trigger_mode="auto",
            action="auto_push",
            outcome="success",
            platform=request.platform,
            source_plugin=request.source_plugin,
            event_type=request.event_type,
            source_key=request.source_key,
            event_id=request.event_id,
            queue_item_id=item_id,
        )
    )


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_detail_keeps_each_live_snapshot_separate_after_cleanup(
    api_env, linked, reverse
):
    store = api_env["store"]

    def snapshot(text, group):
        return build_request_from_legacy_live_entry(
            "777",
            "start",
            {
                "message": [{"type": "text", "data": {"text": text}}],
                "groups": [group],
                "users": [],
            },
            session_id="777:123",
        )

    first = snapshot("A", "1001")
    if reverse:
        b = await store.enqueue(snapshot("B", "1002"))
    a = await store.enqueue(first)
    old = await _legacy_record(store, first, item_id=a.item_id if linked else None)
    if not reverse:
        assert (await _api(api_env, f"queue/{a.item_id}"))["records"][0]["id"] == old
        b = await store.enqueue(snapshot("B", "1002"))
    assert a.item_id != b.item_id
    detail = await _api(api_env, f"queue/{a.item_id}")
    await _api(api_env, "queue/ignore", {"items": [_selection(detail)]})
    records = (await _api(api_env, f"queue/{a.item_id}"))["records"]
    assert len(records) == 1 + int(linked)
    record = records[0]
    assert record["queue_item_id"] == a.item_id
    assert record["targets"][0]["target_id"] == "1001"
    assert not (await _api(api_env, f"queue/{b.item_id}"))["records"]

    async with api_env["dispatcher"].session() as db, db.begin():
        deleted, _ = await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31), session=db
        )
    assert deleted == 1
    assert not (await _api(api_env, f"queue/{b.item_id}"))["records"]
    records = (await _api(api_env, "records"))["items"]
    assert {r["id"] for r in records} == {record["id"], old}
    assert all(r["queue_item_id"] is None for r in records)


async def test_event_only_legacy_records_require_an_unambiguous_non_pin(api_env):
    store = api_env["store"]
    request = replace(
        _claim_request("1001"),
        summary="first",
        subscription_scope={"group:1001": "", "group:1002": ""},
    )
    first = await store.enqueue(request)
    old = await _legacy_record(store, request)
    (record,) = (await _api(api_env, f"queue/{first.item_id}"))["records"]
    assert record["id"] == old and record["queue_item_id"] is None

    second = await store.enqueue(replace(_claim_request("1002"), summary="second"))
    assert second.item_id != first.item_id
    pin = replace(request, event_type=EVENT_TYPE_PINNED)
    pinned = await store.enqueue(pin)
    await _legacy_record(store, pin)
    for item in (first, second, pinned):
        assert not (await _api(api_env, f"queue/{item.item_id}"))["records"]
    assert (await _api(api_env, "records"))["total"] == 2


@pytest.mark.parametrize("alias", ["video", "live_session", "live_source"])
async def test_legacy_event_aliases_need_a_single_snapshot_even_after_cleanup(
    api_env, alias
):
    store = api_env["store"]
    if alias == "video":
        request = replace(_claim_request("1001"), summary="A")
        other = replace(_claim_request("1002"), summary="B", event_type="video")
    else:

        def live(room, event, group):
            return build_request_from_legacy_live_entry(
                room,
                "start",
                {
                    "groups": [group],
                    "message": [{"type": "text", "data": {"text": group}}],
                },
                session_id=event,
            )

        request = live("777", "777:1234", "1001")
        other = live("0777" if alias == "live_source" else "777", "0777:1234", "1002")
    first = await store.enqueue(request)
    path = f"queue/{first.item_id}"
    direct = await _legacy_record(store, request, item_id=first.item_id)
    await _legacy_record(store, request)
    historical = await _legacy_record(store, other)
    assert [r["id"] for r in (await _api(api_env, path))["records"]][0] == historical
    second = await store.enqueue(other)
    assert first.item_id != second.item_id
    assert [r["id"] for r in (await _api(api_env, path))["records"]] == [direct]
    peer = await _api(api_env, f"queue/{second.item_id}")
    assert not peer["records"]
    await _api(api_env, "queue/ignore", {"items": [_selection(peer)]})
    async with api_env["dispatcher"].session() as db, db.begin():
        deleted, _ = await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31), session=db
        )
    assert deleted == 1
    assert [r["id"] for r in (await _api(api_env, path))["records"]] == [direct]


@pytest.mark.parametrize(
    "kind, original, alias", [("start", "777", "0777"), ("end", "0777", "777")]
)
async def test_cleaned_live_alias_with_identical_preview_and_recipient_stays_global(
    api_env, kind, original, alias
):
    store = api_env["store"]

    def live(room, suffix, groups):
        message = [{"type": "text", "data": {"text": "直播" * 110 + suffix}}]
        req = build_request_from_legacy_live_entry(
            room,
            kind,
            {"groups": groups, "message": message},
            session_id=f"{room}:123:4",
        )
        req.targets[0] = replace(
            req.targets[0], status="sent", part_progress=1, total_parts=1
        )
        return req

    first = live(original, "A", ["1001"])
    second = live(alias, "B", ["1001", "1002"])
    assert first.summary == second.summary and first.summary.endswith("…")
    a = await store.enqueue(first)
    item = await store.get_item(a.item_id)
    old = await store.record_delivery(
        store._item_record(
            item,
            item.targets,
            trigger_mode="auto",
            action="auto_push",
            outcome="success",
            reason="",
        )
    )
    b = await store.enqueue(second)
    assert a.item_id != b.item_id
    direct = await _legacy_record(store, second, item_id=b.item_id)
    path = f"queue/{b.item_id}"
    assert [r["id"] for r in (await _api(api_env, path))["records"]] == [direct]

    async with api_env["dispatcher"].session() as db, db.begin():
        deleted, _ = await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31), session=db
        )
    assert deleted == 1
    assert [r["id"] for r in (await _api(api_env, path))["records"]] == [direct]
    records = {r["id"]: r for r in (await _api(api_env, "records"))["items"]}
    assert records[old]["queue_item_id"] is None
    assert records[old]["source_key"] == original
    assert records[old]["targets"][0]["target_id"] == "1001"


@pytest.mark.parametrize("identity", ["", "previous"])
async def test_same_source_legacy_history_checks_subscription_identity(
    api_env, identity
):
    store = api_env["store"]
    req = _claim_request("1001")
    req.targets[0] = replace(req.targets[0], status="sent")
    item = await store.enqueue(req)
    old = await _legacy_record(store, req)
    async with api_env["dispatcher"].session() as db, db.begin():
        db.add(
            PushDecision(
                event_key=item.dedupe_key,
                target_key="group:1001",
                subscription_id=identity,
                decision="sent",
            )
        )
    detail = await _api(api_env, f"queue/{item.item_id}")
    assert [r["id"] for r in detail["records"]] == ([] if identity else [old])


async def test_corrupt_targets_do_not_hide_other_records_or_invent_receipts(api_env):
    store = api_env["store"]
    request = _claim_request("1001")
    pk = (await store.enqueue(request)).item_id
    valid = TargetRecordSnapshot("onebot", "group", "1001", "uncertain").to_dict()
    bad_targets = [
        None,
        {**valid, "part_progress": None},
        {**valid, "target_id": 1001},
        {**valid, "status": None},
        {**valid, "error": "\ud800"},
    ]
    raw = [
        ("[]", 0),
        ("not json", 1),
        ("null", 0),
        (json.dumps([valid]), 2),
        (json.dumps([*bad_targets, valid]), len(bad_targets) + 1),
        (json.dumps([valid]), 1),
    ]
    ids = [await _legacy_record(store, request, item_id=pk) for _ in raw]
    async with api_env["dispatcher"].session() as db, db.begin():
        for key, (payload, total) in zip(ids, raw, strict=True):
            await db.execute(
                update(PushDeliveryRecord)
                .where(PushDeliveryRecord.id == key)
                .values(
                    target_total=total,
                    targets_json=payload,
                    outcome="failed" if key == ids[-1] else "success",
                )
            )
    page = await _api(api_env, "records")
    detail = await _api(api_env, f"queue/{pk}")
    assert page["total"] == len(raw)
    assert page["items"] == detail["records"]
    for index, row in enumerate(reversed(page["items"])):
        assert row["targets_incomplete"] is (index != len(raw) - 1)
        assert row["target_total"] == raw[index][1] and row["target_succeeded"] == 0
        assert row["targets"] == ([] if index < 3 else [valid])


async def test_literal_keyword_in_queue_and_history(api_env):
    rows = [
        ("a", "grass_bot", ""),
        ("b", "grassXbot", ""),
        ("grass%bot", "", ""),
        ("d", "", "grass/bot"),
        ("e", "", r"grass\bot"),
        ("f", "", "grass/_%bot"),
    ]
    for key, name, body in rows:
        await api_env["store"].enqueue(
            replace(
                _claim_request("1001"), source_key=key, source_name=name, summary=body
            )
        )
    for endpoint in ("queue", "records"):
        for keyword, expected in [
            ("GrAss_bot", "a"),
            ("grass%bot", "grass%bot"),
            ("grass/bot", "d"),
            (r"grass\bot", "e"),
            ("/_%", "f"),
        ]:
            result = await _api(api_env, f"{endpoint}?{urlencode({'q': keyword})}")
            assert result["total"] == 1
            assert result["items"][0]["source_key"] == expected
        if endpoint == "queue":
            items = (await _api(api_env, "queue"))["items"]
            await _api(api_env, "queue/ignore", {"items": list(map(_selection, items))})


async def test_pagination_counts_messages_and_keeps_total_on_empty_page(api_env):
    for event_id in ("1", "2", "3"):
        await api_env["store"].enqueue(
            replace(_claim_request("1001", "1002"), event_id=event_id)
        )
    for endpoint in ("queue", "records"):
        all_items = (await _api(api_env, endpoint))["items"]
        assert len(all_items) == 3
        for page in (1, 2, 3):
            result = await _api(api_env, f"{endpoint}?page_size=2&page={page}")
            assert result["total"] == 3
            assert result["items"] == all_items[(page - 1) * 2 : page * 2]
        assert all(len(row["targets"]) == 2 for row in all_items)
        if endpoint == "queue":
            assert [row["event_id"] for row in all_items] == ["1", "2", "3"]
            await _api(
                api_env, "queue/ignore", {"items": list(map(_selection, all_items))}
            )


@pytest.mark.parametrize(
    "endpoint",
    [
        "queue",
        "records",
        "queue?category=bilibili_dynamic",
        "queue?q=100",
        "queue?q=100&page=2",
    ],
)
async def test_count_and_page_share_a_snapshot(api_env, monkeypatch, endpoint):
    await api_env["store"].enqueue(_claim_request("1001"))
    item = (await _api(api_env, "queue"))["items"][0]
    before = await _api(api_env, endpoint)
    table = "pushqueueitem" if endpoint.startswith("queue") else "pushdeliveryrecord"
    changed = False

    def after_read(method):
        async def read(db, stmt, *args, **kwargs):
            nonlocal changed
            result = await method(db, stmt, *args, **kwargs)
            sql = str(stmt).lower()
            if not changed and table in sql and "count(" in sql:
                changed = True
                ignored = await _api(
                    api_env, "queue/ignore", {"items": [_selection(item)]}
                )
                assert ignored["ignored_ids"] == [item["id"]]
            return result

        return read

    # Force a real commit immediately after the count, even for a combined SELECT.
    for name in ("scalar", "execute"):
        monkeypatch.setattr(AsyncSession, name, after_read(getattr(AsyncSession, name)))
    middle = await _api(api_env, endpoint)
    assert changed and middle == before
    after = await _api(api_env, endpoint)
    assert after["total"] == len(after["items"]) == 1 - before["total"]


async def test_detail_reads_targets_attempts_and_records_from_one_snapshot(
    api_env, monkeypatch
):
    store, dispatcher = api_env["store"], api_env["dispatcher"]
    # Allow a writer to commit while the detail's read transaction remains open.
    async with dispatcher.session() as db:
        assert await db.scalar(text("PRAGMA journal_mode=WAL")) == "wal"
    handler = _SimpleHandler({"100": {"1001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    item = await store.enqueue(_claim_request("1001"))
    endpoint = f"queue/{item.item_id}"
    before = await _api(api_env, endpoint)
    original = type(store).get_item
    changed = False

    async def release_after_read(self, *args, **kwargs):
        nonlocal changed
        row = await original(self, *args, **kwargs)
        if not changed:
            changed = True
            release = await _api(
                api_env, "queue/release", {"items": [_selection(before)]}
            )
            await dispatcher.wait_for_batch(release["batch"]["id"])
        return row

    with monkeypatch.context() as patch:
        patch.setattr(type(store), "get_item", release_after_read)
        during = await _api(api_env, endpoint)
    after = await _api(api_env, endpoint)
    assert changed and handler.sent == [("201", "1001")]
    assert during == before
    assert after["status"] == "completed"
    assert after["delivery_attempts"][0]["status"] == "confirmed"
    assert after["records"][0]["outcome"] == "success"


async def test_unlinked_history_requires_consistent_summary_and_every_target(api_env):
    store = api_env["store"]
    req = build_request_from_legacy_live_entry(
        "777",
        "start",
        {
            "message": [{"type": "text", "data": {"text": "B"}}],
            "groups": ["1002"],
        },
        session_id="777:123",
    )
    target = TargetRecordSnapshot("onebot", "group", "1002", "sent", 1, 1)
    record = DeliveryRecordInput(
        trigger_mode="auto",
        action="auto_push",
        outcome="success",
        platform=req.platform,
        source_plugin=req.source_plugin,
        event_type=req.event_type,
        source_key=req.source_key,
        event_id=req.event_id,
        summary=req.summary,
        targets=(target,),
    )
    matching = await store.record_delivery(record)
    # More conflicting records than fit on a page. Filter before LIMIT.
    for n in range(20):
        await store.record_delivery(replace(record, summary=f"other {n}"))
    for targets in (
        (replace(target, channel="official_qq"),),
        (replace(target, target_type="user"),),
        (replace(target, target_id="1001"),),
        (target, replace(target, target_id="1001")),
    ):
        await store.record_delivery(replace(record, targets=targets))
    current = await store.enqueue(req)
    detail = await _api(api_env, f"queue/{current.item_id}")
    assert [r["id"] for r in detail["records"]] == [matching]
    assert (await _api(api_env, "records"))["total"] == 25


async def test_record_and_release_eligibility_survive_concurrent_ignore(
    api_env, monkeypatch
):
    store, dispatcher = api_env["store"], api_env["dispatcher"]
    request = _claim_request("1001")
    item = await store.enqueue(request)
    dispatcher.register_handler("dynamic_monitor", _SimpleHandler({"100": {"1001"}}))
    await _legacy_record(store, request, item_id=item.item_id)
    detail = await _api(api_env, f"queue/{item.item_id}")
    before = await _api(api_env, "records")
    assert before["items"][0]["can_re_release"]
    assert before["items"][0]["queue_item_version"] == detail["version"]
    original = dispatcher.list_records

    async def commit_between(*args, **kwargs):
        result = await original(*args, **kwargs)
        ignored = await _api(api_env, "queue/ignore", {"items": [_selection(detail)]})
        assert ignored["ignored_ids"] == [item.item_id]
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "list_records", commit_between)
        assert await _api(api_env, "records") == before
    after = await _api(api_env, "records")
    assert after["total"] == 2
    assert not after["items"][-1]["can_re_release"]
    assert after["items"][-1]["queue_item_version"] > detail["version"]


@pytest.mark.parametrize(
    "endpoint", ["queue?status=active", "batches", "batches/{bid}"]
)
async def test_summary_and_running_phases_are_atomic(api_env, monkeypatch, endpoint):
    dispatcher = api_env["dispatcher"]
    entered, resume = asyncio.Event(), asyncio.Event()

    class Handler(_SimpleHandler):
        async def send_to_target(self, *args, **kwargs):
            entered.set()
            await resume.wait()
            return await super().send_to_target(*args, **kwargs)

    dispatcher.register_handler("dynamic_monitor", Handler({"100": {"1001"}}))
    item = await api_env["store"].enqueue(_claim_request("1001"))
    row = await _api(api_env, f"queue/{item.item_id}")
    original = AsyncSession.execute
    reader = asyncio.current_task()
    bid = None
    settled = False

    async def advance_after_read(db, stmt, *args, **kwargs):
        nonlocal bid, settled
        result = await original(db, stmt, *args, **kwargs)
        if asyncio.current_task() is not reader:
            return result
        sql = str(stmt)
        if bid is None and "pushqueueitem" in sql and "GROUP BY" in sql:
            release = await _api(api_env, "queue/release", {"items": [_selection(row)]})
            bid = release["batch"]["id"]
            await asyncio.wait_for(entered.wait(), 5)
        elif bid is not None and not settled and "pushbatch" in sql:
            settled = True
            resume.set()
            await dispatcher.wait_for_batch(bid)
        return result

    try:
        before = await _api(api_env, "summary")
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "execute", advance_after_read)
            assert await _api(api_env, "summary") == before
        assert bid is not None
        running = await _api(api_env, "summary")
        assert (running["pending_count"], running["active_batches"]) == (0, 1)
        endpoint = endpoint.format(bid=bid)
        before = await _api(api_env, endpoint)
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "execute", advance_after_read)
            assert await _api(api_env, endpoint) == before
        assert settled
        assert await _api(api_env, endpoint) != before
    finally:
        resume.set()
        if bid is not None:
            await dispatcher.wait_for_batch(bid)


async def test_attempt_progress_is_independent_of_approval_version(api_env):
    item = await api_env["store"].enqueue(_claim_request("1001", "1002"))
    dispatcher = api_env["dispatcher"]

    async def read():
        detail = await _api(api_env, f"queue/{item.item_id}")
        (row,) = (await _api(api_env, "queue"))["items"]
        assert row["progress_version"] == detail["progress_version"]
        return detail

    initial = await read()
    target = initial["targets"][0]["id"]
    seen = {initial["progress_version"]}
    # A frozen clock and unchanged target cursor must not hide a receipt.
    now = utcnow()
    for state in (
        "confirmed",
        "rejected",
        "not_sent",
        "unknown",
        "missing",
        "legacy_unknown",
    ):
        async with dispatcher.session() as db, db.begin():
            attempt = PushAttempt(
                target_pk=target,
                batch_id=1,
                part_key="body:0",
                status=state if state in ("missing", "legacy_unknown") else "reserved",
                updated_at=now,
            )
            db.add(attempt)
        for new_status in [None, state] if attempt.status == "reserved" else [None]:
            if new_status:
                async with dispatcher.session() as db, db.begin():
                    await db.execute(
                        update(PushAttempt)
                        .where(PushAttempt.id == attempt.id)
                        .values(status=new_status, updated_at=now)
                    )
            current = await read()
            assert current["version"] == initial["version"]
            assert current["progress_version"] not in seen
            assert current["delivery_attempts"][0]["status"] == (
                new_status or attempt.status
            )
            seen.add(current["progress_version"])


@pytest.mark.parametrize("offset", [0, -1])
async def test_legacy_x_remaining(api_env, offset):
    from shared.push import CHANNEL_OFFICIAL_QQ, build_request_from_legacy_x_pending

    env = api_env
    dispatcher = env["dispatcher"]
    store = env["store"]
    started, resume = asyncio.Event(), asyncio.Event()

    class Held(_SimpleHandler):
        async def prepare_message(self, *args, **kwargs):
            started.set()
            await resume.wait()
            return await super().prepare_message(*args, **kwargs)

    handler = Held({"alice": {"1001", "OPEN_B"}})
    dispatcher.register_handler("x_monitor", handler)
    await env["ch_svc"].record_channel_disconnected(
        CHANNEL_OFFICIAL_QQ, still_connected=False
    )

    def legacy(n):
        return build_request_from_legacy_x_pending(
            "alice",
            tweet_id="201",
            fingerprint="roster:aaa",
            group_entries=[("1001", 0), ("OPEN_B", n)],
            user_entries=[],
        )

    item = await store.enqueue(legacy(0))
    path = "queue/" + str(item.item_id)
    prev = await _api(env, path)
    release = await _api(env, "queue/release", {"items": [_selection(prev)]})
    bid = release["batch"]["id"]
    try:
        await asyncio.wait_for(started.wait(), 3)
        merge = await store.enqueue(legacy(offset))
        assert merge.item_id == item.item_id
        detail = await _api(env, path)
        summary = await _api(env, "summary")
        queue = await _api(env, "queue")
        assert queue["total"] == summary["pending_count"] == 1
        if offset == -1:
            # The old stop marker proves neither delivery nor a safe retry.
            assert detail["target_counts"]["uncertain"] == 1
            assert not (
                await _api(env, "queue/release", {"items": [_selection(detail)]})
            )["accepted_ids"]
            ignored = await _api(env, "queue/ignore", {"items": [_selection(detail)]})
            assert ignored["ignored_ids"] == [item.item_id]
            assert (await _api(env, "summary"))["pending_count"] == 0
    finally:
        resume.set()
        await dispatcher.wait_for_batch(bid)


@pytest.mark.parametrize("change", ["none", "offline", "handler"])
async def test_detail_during_media(api_env, change, monkeypatch):
    from shared.push import CHANNEL_OFFICIAL_QQ

    env = api_env
    dispatcher = env["dispatcher"]
    store = env["store"]
    dispatcher.register_handler(
        "dynamic_monitor", _SimpleHandler({"100": {"1001", "OPEN_B"}})
    )
    await env["ch_svc"].record_channel_disconnected(
        CHANNEL_OFFICIAL_QQ, still_connected=False
    )
    req = _claim_request("1001", "OPEN_B")
    item = await store.enqueue(req)
    path = f"queue/{item.item_id}"
    prev = await _api(env, path)
    release = await _api(env, "queue/release", {"items": [_selection(prev)]})
    await dispatcher.wait_for_batch(release["batch"]["id"])
    await env["ch_svc"].record_channel_connected(CHANNEL_OFFICIAL_QQ)
    before = await _api(env, path)
    from admin.services.push import presenters

    orig = asyncio.to_thread
    entered, resume = asyncio.Event(), asyncio.Event()

    async def block_media(fn, *args, **kwargs):
        if fn is presenters._inspect_queue_media:
            entered.set()
            await resume.wait()
        return await orig(fn, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(asyncio, "to_thread", block_media)
        read = asyncio.create_task(_api(env, path))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if change == "handler":
                dispatcher.unregister_handler("dynamic_monitor")
            elif change == "offline":
                await env["ch_svc"].record_channel_disconnected(
                    CHANNEL_OFFICIAL_QQ, still_connected=False
                )
        finally:
            resume.set()
            during = await read
    after = await _api(env, path)

    def view(item):
        return (
            item["handler_available"],
            item["targets"][1]["channel_available"],
            item["records"][0]["can_re_release"],
        )

    assert during in (before, after)
