"""Detection cache: identical images reuse replies; admins review, edit and delete them."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_image_helpers import image_event
from fastapi import HTTPException
from nonebot.adapters.onebot.v11 import MessageSegment
from PIL import Image
from test_config_service_load_perf import db_context as db_context

import plugins.ai_image_detector as plugin
import plugins.ai_image_detector.cache as cache
from admin.api.v1 import ai_image_cache as cache_api
from admin.schemas.ai_image_cache import AiImageCacheUpdate
from shared.config.ai_image import detection_fingerprint
from shared.config.types import AppConfigSnapshot

CURRENT = detection_fingerprint(AppConfigSnapshot())


def _png(color: str = "red") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (900, 600), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def config(db_context, monkeypatch):
    _, factory, *_ = db_context
    monkeypatch.setattr(cache, "get_session", factory)
    monkeypatch.setattr(cache_api, "get_session", factory)
    service = SimpleNamespace(snapshot=AppConfigSnapshot())
    service.get_snapshot = lambda: service.snapshot
    for module in (cache, cache_api, plugin):
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    return service


@pytest.fixture
def stored(config):
    async def save(
        digest: str,
        result: str,
        fingerprint: str = CURRENT,
        data=None,
        max_entries: int = 500,
    ):
        config.snapshot = replace(
            config.snapshot, ai_image_cache_max_entries=max_entries
        )
        await cache.store_result(
            digest,
            _png() if data is None else data,
            "image/png",
            result,
            fingerprint,
            generation=cache.cache_state.generation,
        )

    return save


async def _entries():
    return (await cache_api.list_cache(None, page=1, page_size=20)).items


@pytest.mark.parametrize("action", ["clear", "disable", "disable_and_clear"])
async def test_cache_changes_invalidate_detection_in_progress(
    config, monkeypatch, action
):
    config.snapshot = replace(config.snapshot, ai_image_local_c2pa_enabled=False)
    monkeypatch.setattr(plugin, "download_image", AsyncMock(return_value=_png()))
    event = image_event(quoted=MessageSegment.image("https://gchat.qpic.cn/a"))

    async def change_during_detection(*_args):
        if action != "clear":
            config.snapshot = replace(config.snapshot, ai_image_cache_enabled=False)
            await plugin._apply_cache_limit(config.snapshot)
        if action != "disable":
            await cache_api.clear_cache(None)
        config.snapshot = replace(config.snapshot, ai_image_cache_enabled=True)
        await plugin._apply_cache_limit(config.snapshot)
        return None, ""

    monkeypatch.setattr(plugin, "_openai_outcome", change_during_detection)
    report = await plugin.detect_quoted_image(None, event)
    assert report and await _entries() == []

    monkeypatch.setattr(plugin, "_openai_outcome", AsyncMock(return_value=(None, "")))
    assert await plugin.detect_quoted_image(None, event) == report
    (entry,) = await _entries()
    assert entry.has_preview and entry.result == report


@pytest.mark.parametrize("action", ["clear", "lower_limit", "disable"])
async def test_cache_policy_checked_after_preview(config, stored, monkeypatch, action):
    await stored("a" * 64, "旧结果")

    async def change_during_preview(render, data):
        if action == "clear":
            await cache_api.clear_cache(None)
        elif action == "lower_limit":
            config.snapshot = replace(config.snapshot, ai_image_cache_max_entries=1)
            await plugin._apply_cache_limit(config.snapshot)
        else:
            config.snapshot = replace(config.snapshot, ai_image_cache_enabled=False)
        return render(data)

    monkeypatch.setattr(
        cache, "asyncio", SimpleNamespace(to_thread=change_during_preview)
    )
    await stored("b" * 64, "新结果")
    expected = {"clear": [], "lower_limit": ["新结果"], "disable": ["旧结果"]}
    assert [row.result for row in await _entries()] == expected[action]


@pytest.mark.asyncio
async def test_results_are_reused_until_the_detection_setup_changes(stored):
    digest = "a" * 64
    await stored(digest, "结论：甲")
    assert await cache.cached_result(digest, CURRENT) == ("结论：甲", False)
    assert await cache.cached_result(digest, "other-setup") is None
    await stored(digest, "结论：乙", "other-setup")
    (entry,) = await _entries()
    assert (entry.result, entry.hit_count, entry.stale) == ("结论：乙", 0, True)
    assert (entry.has_preview, entry.size_bytes) == (True, len(_png()))
    assert await cache.cached_result(digest, "other-setup") == ("结论：乙", False)
    assert (await _entries())[0].hit_count == 1


@pytest.mark.asyncio
async def test_admin_edits_win_and_are_never_pruned(stored):
    for index in range(3):
        await stored(f"{index:064x}", f"结论：{index}", max_entries=2)
    entries = await _entries()
    assert [entry.result for entry in entries] == ["结论：2", "结论：1"]

    target = entries[1]
    edited = await cache_api.update_cache_entry(
        AiImageCacheUpdate(result="  结论：管理员复核\r\n已确认\n"), None, target.id
    )
    assert (edited.result, edited.edited, edited.stale) == (
        "结论：管理员复核\n已确认",
        True,
        False,
    )
    # 重新检测与配置变化都不覆盖管理员的修改。
    await stored(target.sha256, "结论：新检测", "other-setup", max_entries=2)
    assert await cache.cached_result(target.sha256, "other-setup") == (
        "结论：管理员复核\n已确认",
        True,
    )
    for index in range(3, 6):
        await stored(f"{index:064x}", f"结论：{index}", max_entries=2)
    assert sorted(entry.result for entry in await _entries()) == [
        "结论：4",
        "结论：5",
        "结论：管理员复核\n已确认",
    ]
    # 调低上限后立即生效，修改过的仍保留。
    page = await cache_api.list_cache(None, page=1, page_size=1)
    assert (page.total, page.unedited_total, len(page.items)) == (3, 2, 1)
    await cache.prune(1)
    page = await cache_api.list_cache(None, page=2, page_size=1)
    assert (page.total, page.unedited_total) == (2, 1)
    assert sorted(entry.result for entry in await _entries()) == [
        "结论：5",
        "结论：管理员复核\n已确认",
    ]


@pytest.mark.asyncio
async def test_deleted_ids_are_never_given_to_another_image(stored):
    await stored("d" * 64, "结论：旧图")
    (old,) = await _entries()
    await cache_api.delete_cache_entry(None, old.id)
    await stored("f" * 64, "结论：新图")
    (new,) = await _entries()
    assert new.id != old.id
    with pytest.raises(HTTPException) as error:
        await cache_api.update_cache_entry(
            AiImageCacheUpdate(result="结论：改错"), None, old.id
        )
    assert error.value.status_code == 404
    assert (await _entries())[0].result == "结论：新图"


@pytest.mark.asyncio
async def test_admin_can_view_previews_and_delete_entries(stored):
    await stored("b" * 64, "结论：有图", data=_png("blue"))
    await stored("c" * 64, "结论：无图", data=b"not an image")
    page = await cache_api.list_cache(None, page=2, page_size=1)
    assert (page.total, len(page.items), page.items[0].result) == (2, 1, "结论：有图")

    with_preview, without_preview = sorted(
        await _entries(), key=lambda entry: not entry.has_preview
    )
    response = await cache_api.get_cache_preview(None, with_preview.id)
    assert response.headers["cache-control"] == "no-store"
    with Image.open(BytesIO(response.body)) as preview:
        assert (preview.format, max(preview.size)) == ("JPEG", 512)
    update = cache_api.update_cache_entry
    for call, status_code in (
        (cache_api.get_cache_preview(None, without_preview.id), 404),
        (update(AiImageCacheUpdate(result="  "), None, without_preview.id), 400),
        (update(AiImageCacheUpdate(result="长" * 4001), None, without_preview.id), 400),
        (update(AiImageCacheUpdate(result="结论"), None, 999), 404),
    ):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == status_code

    await cache_api.delete_cache_entry(None, with_preview.id)
    with pytest.raises(HTTPException) as error:
        await cache_api.delete_cache_entry(None, with_preview.id)
    assert error.value.status_code == 404
    assert (await cache_api.clear_cache(None)).deleted == 1
    assert await _entries() == []


async def test_disable_commit_revokes_detection_even_if_reloads_coalesce(
    db_context, monkeypatch
):
    from admin.api.v1 import settings
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", factory)
    for module in (plugin, cache, cache_api, settings):
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    monkeypatch.setattr(cache, "get_session", factory)
    monkeypatch.setattr(cache_api, "get_session", factory)
    await service.set_settings({"ai_image_local_c2pa_enabled": "false"})
    await service.load()
    started, resume = asyncio.Event(), asyncio.Event()
    reloading, release = asyncio.Event(), asyncio.Event()
    snapshots = []

    async def hold_reload(snapshot):
        snapshots.append(snapshot.ai_image_cache_enabled)
        reloading.set()
        await release.wait()

    async def wait_for_result(*args):
        started.set()
        await resume.wait()
        return None, ""

    service.register_reload_callback(hold_reload)
    service.register_reload_callback(plugin._apply_cache_limit)
    monkeypatch.setattr(plugin, "download_image", AsyncMock(return_value=_png()))
    monkeypatch.setattr(plugin, "_openai_outcome", wait_for_result)
    event = image_event(quoted=MessageSegment.image("https://gchat.qpic.cn/a"))
    reload = service.reload
    committed = asyncio.Queue()

    async def after_patch():
        committed.put_nowait(None)
        return await reload()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        detection = tasks.create_task(plugin.detect_quoted_image(None, event))
        await started.wait()
        tasks.create_task(reload())
        await reloading.wait()
        monkeypatch.setattr(service, "reload", after_patch)
        requests = []
        for enabled in (False, True):
            body = SettingsUpdateRequest(ai_image_cache_enabled=enabled)
            requests.append(tasks.create_task(settings.update_settings(body, None)))
            await committed.get()
        release.set()
        await asyncio.gather(*requests)
        assert snapshots == [True, True]
        resume.set()
    assert detection.result()
    assert await _entries() == []
    assert await plugin.detect_quoted_image(None, event)
    assert len(await _entries()) == 1


async def test_rollback_does_not_revoke_cache_writes(db_context, monkeypatch):
    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", factory)
    generation = cache.cache_state.generation
    with pytest.raises(ValueError, match="代理"):
        await service.set_settings_with_proxy_check(
            {"ai_image_cache_enabled": "false", "x_proxy_id": "missing"}
        )
    assert cache.cache_state.generation == generation
