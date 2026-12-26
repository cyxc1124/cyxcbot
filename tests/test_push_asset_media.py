"""Old, image-only snapshots must survive reuse without relying on file age."""

import gc
import json
import os
import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncScalarResult
from test_push_maintenance import request
from test_push_queue import isolated_push_db as isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import PushQueueItem
from shared.push import (
    PushQueueStore,
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_x_pending,
    media,
    queue_store,
)


def _old_image():
    ref = media.store_bytes(b"old image", ext="png")
    path = media.resolve_media_path(ref)
    os.utime(path, (1, 1))
    return ref, path


def _prepare(ref, event="201"):
    return build_request_from_legacy_dynamic_entry(
        "100",
        {
            "dynamic_id": event,
            "groups": ["10001"],
            "message": [{"type": "image", "data": {"file": ref}}],
        },
    )


def _prepare_x(items):
    return build_request_from_legacy_x_pending(
        "100",
        tweet_id="201",
        fingerprint="fp",
        group_entries=[("10001", 0)],
        user_entries=[],
        tweet_payload={"media_items": items},
    )


@pytest.mark.parametrize("outcome", ["commit", "rollback", "discard"])
async def test_legacy_x_media_held_from_validation_to_outer_transaction(
    isolated_push_db, monkeypatch, outcome
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ref, path = _old_image()
    original = media._matches_digest
    verified = []

    def verify(candidate):
        assert media.prune_unreferenced_media(set()) == 0
        verified.append(candidate)
        return original(candidate)

    with monkeypatch.context() as patch:
        patch.setattr(media, "_matches_digest", verify)
        prepared = _prepare_x([{"file": ref}])
    assert verified == [path] and prepared.media_status == "available"
    assert await store.cleanup_terminal_items() == (0, 0)
    if outcome == "discard":
        del prepared
        gc.collect()
    else:
        async with session() as db:
            item = await store.enqueue(prepared, session=db)
            assert await PushQueueStore().cleanup_terminal_items(
                now=utcnow() + timedelta(days=365), prune_media_min_age_seconds=0
            ) == (0, 0)
            if outcome == "commit":
                await db.commit()
            else:
                await db.rollback()
    if outcome == "commit":
        assert await store.cleanup_terminal_items() == (0, 0)
        row = await store.get_item(item.item_id)
        assert json.loads(row.payload_json)["media_items"] == [{"file": ref}]
        assert media.resolve_media_path(ref) == path
        await store.ignore_items([item.item_id])
        assert await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31)
        ) == (1, 1)
    else:
        assert await store.cleanup_terminal_items() == (0, 1)
    assert not path.exists()


async def test_legacy_x_remote_and_missing_local_media(isolated_push_db):
    ref, path = _old_image()
    path.unlink()
    assert _prepare_x([ref]).media_status == "missing"
    assert (
        _prepare_x([{"url": "https://example.org/image"}]).media_status == "available"
    )
    assert _prepare_x([]).media_status == "none"


async def _assert_readable(store, item_id):
    item = await store.get_item(item_id)
    assert item.status == "pending"
    checked = media.inspect_snapshot_media(
        item.payload_json, item.media_status, item.media_note, {}
    )
    assert checked.status == "available" and checked.release_blocked_reason is None
    segments, missing = media.materialize_push_segments(
        json.loads(item.payload_json)["segments"]
    )
    assert not missing and segments[0]["data"]["file"].startswith("base64://")


async def test_prepared_reference_held_before_digest_and_released_on_discard(
    isolated_push_db, monkeypatch
):
    ref, path = _old_image()
    original = media._matches_digest

    def verify(candidate):
        assert media.prune_unreferenced_media(set()) == 0
        return original(candidate)

    monkeypatch.setattr(media, "_matches_digest", verify)
    first, second = _prepare(ref), _prepare(ref)
    assert first.media_status == second.media_status == "available"
    del first
    gc.collect()
    assert await PushQueueStore().cleanup_terminal_items() == (0, 0)
    del second
    gc.collect()
    assert await PushQueueStore().cleanup_terminal_items() == (0, 1)
    assert not path.exists()


@pytest.mark.parametrize("freeze", [False, True])
@pytest.mark.parametrize("outcome", ["commit", "rollback", "rollback_savepoint"])
async def test_hold_follows_outer_transaction(isolated_push_db, freeze, outcome):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ref, path = _old_image()
    prepared = _prepare(ref)
    if freeze:
        item = await store.enqueue(request("201", "10001"))
    async with session() as db:
        # Establish the physical SQLite transaction before the first savepoint.
        await db.execute(
            update(PushQueueItem).where(PushQueueItem.id == -1).values(version=1)
        )
        async with db.begin_nested() as nested:
            if freeze:
                assert await store.update_item_payload_segments(
                    item.item_id, prepared.payload["segments"], session=db
                )
            else:
                item = await store.enqueue(prepared, session=db)
            if outcome == "rollback_savepoint":
                await nested.rollback()
        assert await PushQueueStore().cleanup_terminal_items(
            now=utcnow() + timedelta(days=365), prune_media_min_age_seconds=0
        ) == (0, 0)
        assert path.exists()
        if outcome == "rollback":
            await db.rollback()
        else:
            await db.commit()
    if outcome == "commit":
        assert await store.cleanup_terminal_items() == (0, 0)
        await _assert_readable(store, item.item_id)
        assert (await store.ignore_items([item.item_id]))[0] == [item.item_id]
        assert await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31)
        ) == (1, 1)
    else:
        assert await store.cleanup_terminal_items() == (0, 1)
    assert not path.exists()


@pytest.mark.parametrize("during_scan", [False, True])
async def test_last_old_reference_removed_as_new_body_reuses_it(
    isolated_push_db, monkeypatch, during_scan
):
    store = PushQueueStore()
    ref, path = _old_image()
    prior = await store.enqueue(_prepare(ref, "200"))
    await store.ignore_items([prior.item_id])
    current = None
    if during_scan:
        close = AsyncScalarResult.close

        async def finish_scan(result):
            nonlocal current
            await close(result)
            # The reader already consumed the last page, but has not unlinked yet.
            current = await PushQueueStore().enqueue(_prepare(ref))

        monkeypatch.setattr(AsyncScalarResult, "close", finish_scan)
    else:
        prepared = _prepare(ref)
        assert prepared.media_status == "available"
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        1,
        0,
    )
    if not during_scan:
        current = await store.enqueue(prepared)
    assert current and path.exists()
    await _assert_readable(store, current.item_id)


@pytest.mark.parametrize("direct", [False, True])
async def test_cleanup_between_automatic_writer_retries(
    isolated_push_db, monkeypatch, direct
):
    store = PushQueueStore()
    ref, path = _old_image()
    if direct:
        plan = request("201", "10001")
        plan.payload = {"segments": [{"type": "image", "data": {"file": ref}}]}
    else:
        plan = _prepare(ref)
    ingest = queue_store.ingest
    calls = 0

    async def busy_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            await ingest(*args, **kwargs)
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("INSERT", (), error)
        assert await PushQueueStore().cleanup_terminal_items() == (0, 0)
        assert path.exists()
        return await ingest(*args, **kwargs)

    monkeypatch.setattr(queue_store, "ingest", busy_once)
    current = await store.enqueue(plan)
    assert calls == 2
    await _assert_readable(store, current.item_id)
    await store.ignore_items([current.item_id])
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        1,
        1,
    )
