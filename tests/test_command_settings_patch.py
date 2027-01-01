"""Concurrent partial command edits must survive a delayed configuration reload."""

import asyncio
import json

import pytest
from fastapi import HTTPException
from test_config_service_load_perf import db_context as db_context


@pytest.fixture
async def command_api(db_context, monkeypatch):
    from admin.api.v1 import settings
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", factory)
    monkeypatch.setattr(settings, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.load()

    async def patch(**fields):
        return await settings.update_settings(SettingsUpdateRequest(**fields), None)

    return service, patch


@pytest.mark.parametrize("target", ["status", "video_query_latest"])
async def test_command_patches_commit_before_either_reload(
    command_api, monkeypatch, target
):
    service, patch = command_api
    reload = service.reload
    barrier = asyncio.Barrier(2)

    async def delayed_reload():
        # 两个请求都已写入才允许热重载，保证二者访问的是同一份旧快照。
        await barrier.wait()
        return await reload()

    monkeypatch.setattr(service, "reload", delayed_reload)
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            patch(command_aliases={"status": {"enabled": False}}),
            patch(command_aliases={target: {"triggers": ["新触发词"]}}),
        )
    saved = json.loads(await service.get_setting("command_aliases"))
    assert saved["status"]["enabled"] is False
    assert saved[target]["triggers"] == ["新触发词"]
    for result in results:
        assert not result.command_aliases["status"].enabled
        assert result.command_aliases[target].triggers == ["新触发词"]


async def test_prefix_patch_checks_latest_persisted_aliases(command_api):
    service, patch = command_api
    aliases = json.dumps({"live_status": {"triggers": ["~status"]}})
    await service.set_settings({"command_aliases": aliases})
    with pytest.raises(HTTPException, match="触发词冲突") as exc:
        await patch(command_extra_prefixes=["~"])
    assert exc.value.status_code == 400
    assert await service.get_setting("command_extra_prefixes") is None
    assert await service.get_setting("command_aliases") == aliases


async def test_alias_patch_checks_latest_prefix_and_rcon_atomically(
    command_api, db_context
):
    from shared.db.models import RustRconBinding

    service, patch = command_api
    _, factory, *_ = db_context
    await service.set_settings({"command_extra_prefixes": '["~"]'})
    async with factory() as session, session.begin():
        session.add(RustRconBinding(alias="server", host="localhost"))
    with pytest.raises(HTTPException, match="RCON") as exc:
        await patch(
            command_aliases={"live_status": {"triggers": ["~server"]}},
            log_level="DEBUG",
        )
    assert exc.value.status_code == 400
    assert await service.get_setting("command_aliases") is None
    assert await service.get_setting("log_level") is None
