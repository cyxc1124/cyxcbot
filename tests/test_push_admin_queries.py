"""Regression coverage for queue and delivery history reads."""

from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _selection

from shared.db.defaults import utcnow
from shared.push import (
    EVENT_TYPE_PINNED,
    DeliveryRecordInput,
    build_request_from_legacy_live_entry,
)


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
    request = replace(_claim_request("1001"), summary="first")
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
