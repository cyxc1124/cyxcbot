"""Global permission drafts are conditional on the edited list's own revision."""

import asyncio
import json

import nonebot
import pytest
from fastapi import HTTPException
from test_config_service_load_perf import db_context as db_context


@pytest.fixture
async def permissions(db_context, monkeypatch):
    from admin.api.v1 import settings
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", factory)
    monkeypatch.setattr(settings, "get_config_service", lambda: service)
    monkeypatch.setattr(nonebot.get_driver().config, "superusers", set())
    await service.load()

    async def patch(**fields):
        return await settings.update_settings(SettingsUpdateRequest(**fields), None)

    return service, patch


@pytest.mark.parametrize("revoke_first", [True, False])
async def test_separate_lists_preserve_revocation_and_runtime(
    permissions, revoke_first
):
    service, patch = permissions
    initial = await patch(
        nonebot_superusers=["10001"], status_check_allowed_qq=["10002"]
    )
    assert nonebot.get_driver().config.superusers == {"10001"}
    revoke = dict(
        nonebot_superusers=[],
        nonebot_superusers_revision=initial.nonebot_superusers_revision,
    )
    grant = dict(
        status_check_allowed_qq=["10003"],
        status_check_allowed_qq_revision=initial.status_check_allowed_qq_revision,
    )
    first, second = (revoke, grant) if revoke_first else (grant, revoke)
    await patch(**first)
    saved = await patch(**second)
    assert (
        saved.nonebot_superusers_revision == saved.status_check_allowed_qq_revision == 2
    )
    assert saved.nonebot_superusers == []
    assert saved.status_check_allowed_qq == ["10003"]
    assert json.loads(await service.get_setting("nonebot_superusers")) == []
    assert json.loads(await service.get_setting("status_check_allowed_qq")) == ["10003"]
    assert not nonebot.get_driver().config.superusers
    assert service.get_snapshot().status_check_allowed_qq == ["10003"]


@pytest.mark.parametrize("key", ["nonebot_superusers", "status_check_allowed_qq"])
async def test_old_permission_patch_conflicts_before_reload(
    permissions, monkeypatch, key
):
    service, patch = permissions
    revision = f"{key}_revision"
    original = service.reload
    committed = asyncio.Event()
    proceed = asyncio.Event()

    async def delayed_reload():
        if not committed.is_set():
            committed.set()
            await proceed.wait()
        return await original()

    monkeypatch.setattr(service, "reload", delayed_reload)
    async with asyncio.timeout(10):
        first = asyncio.create_task(patch(**{key: ["10001"], revision: 0}))
        try:
            await committed.wait()
            assert getattr(service.get_snapshot(), revision) == 0
            with pytest.raises(HTTPException) as conflict:
                await patch(**{key: ["10002"], revision: 0})
            assert conflict.value.status_code == 409
        finally:
            proceed.set()
            await first

    # An old client omitting the revision cannot overwrite a versioned list.
    with pytest.raises(HTTPException) as missing:
        await patch(**{key: []})
    assert missing.value.status_code == 409
    assert json.loads(await service.get_setting(key)) == ["10001"]
    assert getattr(service.get_snapshot(), revision) == 1
    updated = await patch(**{key: [], revision: 1})
    assert getattr(updated, revision) == 2
    assert getattr(updated, key) == []


async def test_conflict_rolls_back_full_patch(permissions):
    service, patch = permissions
    original = await patch(status_check_allowed_qq=["10001"])
    with pytest.raises(HTTPException) as conflict:
        await patch(
            nonebot_superusers=["20002"],
            nonebot_superusers_revision=0,
            status_check_allowed_qq=[],
            status_check_allowed_qq_revision=0,
            log_level="DEBUG",
            command_extra_prefixes=["~"],
        )
    assert conflict.value.status_code == 409
    assert await service.get_setting("nonebot_superusers_revision") is None
    assert await service.get_setting("nonebot_superusers") is None
    assert await service.get_setting("log_level") is None
    assert await service.get_setting("command_extra_prefixes") is None
    assert service.get_snapshot().status_check_allowed_qq == ["10001"]
    assert not nonebot.get_driver().config.superusers
    updated = await patch(
        nonebot_superusers=["20002"],
        nonebot_superusers_revision=0,
        status_check_allowed_qq=[],
        status_check_allowed_qq_revision=original.status_check_allowed_qq_revision,
        log_level="DEBUG",
        command_extra_prefixes=["~"],
    )
    assert updated.nonebot_superusers_revision == 1
    assert updated.status_check_allowed_qq_revision == 2
    assert updated.command_extra_prefixes == ["~"]
    assert updated.log_level == "DEBUG"
