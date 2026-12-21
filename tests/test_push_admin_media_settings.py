"""Read-only inspection of persisted media and simultaneous settings edits."""

import asyncio
import hashlib
import threading
from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _selection
from test_push_media_identity import _prepare

from shared.db.models import SystemSetting
from shared.notify import pending_media
from shared.push import CHANNEL_OFFICIAL_QQ, build_request_from_legacy_live_entry, media

api_env = _api_env


async def test_concurrent_first_settings_patches_are_atomic(api_env, monkeypatch):
    key = "push_target_interval_seconds"
    assert await api_env["cfg"].get_setting(key) is None
    original = AsyncSession.get
    barrier = asyncio.Barrier(2)

    async def synchronize_empty_reads(session, model, ident, *args, **kwargs):
        row = await original(session, model, ident, *args, **kwargs)
        if model is SystemSetting and ident == key and row is None:
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return row

    monkeypatch.setattr(AsyncSession, "get", synchronize_empty_reads)
    patches = [
        {key: 20, "push_auto_rate_limit_enabled": True},
        {key: 30, "dynamic_online_push_timeout_minutes": 60},
    ]
    responses = await asyncio.gather(
        *(
            api_env["client"].patch(
                "/api/v1/push/settings", json=patch, headers=api_env["admin_headers"]
            )
            for patch in patches
        )
    )
    assert [r.status_code for r in responses] == [200, 200]
    saved = await _api(api_env, "settings")
    assert saved[key] in (20, 30)
    assert saved["push_auto_rate_limit_enabled"] is True
    assert saved["dynamic_online_push_timeout_minutes"] == 60
    await api_env["cfg"].reload()
    assert await _api(api_env, "settings") == saved


async def test_queue_reads_recheck_local_files_without_changing_snapshot(
    api_env, monkeypatch, tmp_path
):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    image = media.store_bytes(b"image", ext=".jpg")
    video = media.store_bytes(b"video", ext=".mp4")
    req = build_request_from_legacy_live_entry(
        "123",
        "start",
        {
            "groups": ["1001"],
            "message": [
                {"type": "image", "data": {"file": image}},
                {"type": "video", "data": {"file": video}},
            ],
        },
        session_id="123:1",
    )
    store = api_env["store"]
    item_id = (await store.enqueue(req)).item_id
    original = await store.get_item(item_id)

    async def check(status):
        expected = media.inspect_media_refs([image, video])
        assert expected[0] == status
        if status == "missing":
            expected = ("missing", media.EMPTY_MEDIA_NOTE)
        (row,) = (await _api(api_env, "queue"))["items"]
        detail = await _api(api_env, f"queue/{item_id}")
        for item in (row, detail):
            assert (item["media_status"], item["media_note"]) == expected
            assert bool(item["release_blocked_reason"]) == (status == "missing")
            assert item["version"] == original.version

    await check("available")
    media.resolve_media_path(image).unlink()
    await check("partial_missing")
    media.resolve_media_path(video).write_bytes(b"other")
    await check("missing")
    current = await store.get_item(item_id)
    assert current.media_status == "available"
    assert current.payload_json == original.payload_json
    media.store_bytes(b"image", ext=".jpg")
    await check("partial_missing")
    media.store_bytes(b"video", ext=".mp4")
    await check("available")


async def test_pure_media_blocks_re_release_until_original_returns(
    api_env, monkeypatch, tmp_path
):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    image = media.store_bytes(b"original")
    request = _claim_request("1001", "OPENID_B")
    request.payload = {
        "segments": [
            {"type": "text", "data": {"text": "  "}},
            {"type": "image", "data": {"file": image}},
        ]
    }
    dispatcher = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"1001", "OPENID_B"}})

    async def prepare(item, **kwargs):
        message = await _prepare(item, **kwargs)
        message.total_parts_by_channel[CHANNEL_OFFICIAL_QQ] = 1
        return message

    handler.prepare_message = prepare
    dispatcher.register_handler("dynamic_monitor", handler)
    pk = (await dispatcher.store.enqueue(request)).item_id
    path = f"queue/{pk}"

    async def release(item, *, at_all=False):
        batch = await _api(
            api_env, "queue/release", {"items": [_selection(item)], "at_all": at_all}
        )
        await dispatcher.wait_for_batch(batch["batch"]["id"])

    stale = await _api(api_env, path)
    assert stale["release_blocked_reason"] is None
    media.resolve_media_path(image).unlink()
    await release(stale, at_all=True)
    assert not handler.sent
    row = await _api(api_env, path)
    assert row["status"] == "pending" and row["delivery_attempts"] == []
    assert row["media_note"] == media.EMPTY_MEDIA_NOTE
    assert "恢复原始媒体" in row["release_blocked_reason"]
    assert all(t["part_progress"] == 0 for t in row["targets"])
    for rec in (row["records"][0], (await _api(api_env, "records"))["items"][0]):
        assert not rec["can_re_release"]
        assert rec["re_release_blocked_reason"] == row["release_blocked_reason"]
        assert rec["target_succeeded"] == 0 and not rec["targets_incomplete"]
    assert media.store_bytes(b"original") == image
    restored = await _api(api_env, path)
    assert restored["release_blocked_reason"] is None
    for rec in (restored["records"][0], (await _api(api_env, "records"))["items"][0]):
        assert rec["can_re_release"] and rec["re_release_blocked_reason"] is None
    await release(restored)
    assert sorted(handler.sent) == [("201", "1001"), ("201", "OPENID_B")]
    assert (await _api(api_env, path))["status"] == "completed"


async def test_queue_checks_files_once_per_page_off_loop(
    api_env, monkeypatch, tmp_path
):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    monkeypatch.setattr(pending_media, "PENDING_MEDIA_DIR", tmp_path / "legacy")
    ref = media.store_bytes(b"shared")
    digest = hashlib.sha256(b"legacy").hexdigest()
    pending_media.PENDING_MEDIA_DIR.mkdir()
    pending_media._path_for(digest).write_bytes(b"broken")
    legacy = "pending-media://" + digest
    payloads = [
        {"media_refs": [ref]},
        {"segments": [{"type": "video", "data": {"file": ref}}]},
        {"media_items": [{"file_path": ref}]},
        {"segments": [{"type": "image", "data": {"file": legacy}}]},
        {"text": legacy, "media_items": [{"url": "https://example.org/remote"}]},
    ]
    for i, payload in enumerate(payloads):
        req = replace(_claim_request("1001"), event_id=str(i), payload=payload)
        await api_env["store"].enqueue(req)

    checked = []
    original = media._matches_digest
    loop_thread = threading.get_ident()

    def verify(path):
        assert threading.get_ident() != loop_thread
        checked.append(path)
        return original(path)

    monkeypatch.setattr(media, "_matches_digest", verify)
    rows = (await _api(api_env, "queue"))["items"]
    assert [r["media_status"] for r in rows] == [
        "available",
        "available",
        "available",
        "missing",
        "none",
    ]
    assert len(checked) == 2


def test_preserve_degradation_and_unrendered_snapshot_notes(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    ref = media.store_bytes(b"retained")
    payload = (
        '{"media_refs":["' + ref + '"],"segments":[{"type":"missing_pending_media"},'
        '{"type":"text","data":{"text":"剩余正文"}}]}'
    )
    stored = ("degraded", "历史快照已有缺失分段")
    assert media.inspect_snapshot_media(payload, *stored, {}) == (*stored, None)
    deferred = ("deferred", "等待重新获取")
    for raw in ["{}", "null", "{broken", '{"media_refs":[42],"segments":[null]}']:
        assert media.inspect_snapshot_media(raw, *deferred, {}) == (*deferred, None)


async def test_legacy_placeholder_requires_remaining_body(
    api_env, monkeypatch, tmp_path
):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    monkeypatch.setattr(pending_media, "PENDING_MEDIA_DIR", tmp_path / "legacy")
    for index, (scheme, caption, expected) in enumerate(
        [
            ("pending-media", "", "missing"),
            ("push-media", "  ", "missing"),
            ("pending-media", "剩余正文", "degraded"),
        ]
    ):
        segments = [{"type": "image", "data": {"file": scheme + "://" + "7" * 64}}]
        if caption:
            segments.append({"type": "text", "data": {"text": caption}})
        request = build_request_from_legacy_live_entry(
            "777",
            "start",
            {"groups": ["1001"], "message": segments},
            session_id=f"777:{index + 1}",
        )
        assert request.media_status == expected
        # Rows already imported by an earlier version carry a stale degraded flag.
        request.media_status = "degraded"
        pk = (await api_env["store"].enqueue(request)).item_id
        detail = await _api(api_env, f"queue/{pk}")
        row = next(i for i in (await _api(api_env, "queue"))["items"] if i["id"] == pk)
        for item in (row, detail):
            assert item["media_status"] == expected
            if expected == "missing":
                assert "没有可发送的正文" in item["media_note"]
                assert "仅保留占位" in item["release_blocked_reason"]
