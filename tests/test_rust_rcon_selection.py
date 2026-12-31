"""RCON selection and binding edits must agree even before the next reload."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from test_config_service_load_perf import db_context as db_context

from admin.schemas.rust_player import RustCheckInConfigUpdateRequest
from admin.schemas.rust_rcon import RustRconBindingCreate, RustRconBindingUpdate
from shared.config.rust_player import (
    CHECKIN_RCON_BINDING_KEY,
    resolve_checkin_rcon_binding,
)


@pytest.fixture
async def rcon(db_context, monkeypatch):
    from admin.api.v1 import rust_players, rust_rcon
    from shared.db.models import RustRconBinding

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", factory)
    monkeypatch.setattr(rust_rcon, "get_session", factory)
    monkeypatch.setattr(rust_rcon, "encrypt_value", lambda _: "")
    for api in (rust_players, rust_rcon):
        monkeypatch.setattr(api, "get_config_service", lambda: service)
    async with factory.begin() as db:
        db.add_all(
            [
                RustRconBinding(id=1, alias="east", host="localhost"),
                RustRconBinding(id=2, alias="west", host="localhost"),
            ]
        )
    await service.load()
    return rust_rcon, rust_players, service, factory


async def _select(players, binding_id, *, max_points=10):
    return await players.update_rust_checkin_config(
        RustCheckInConfigUpdateRequest(
            min_points=1,
            max_points=max_points,
            online_bonus_points=50,
            steam_bind_bonus_points=200,
            rcon_binding_id=binding_id,
        ),
        None,
    )


async def _create(bindings):
    return await bindings.create_rust_rcon_binding(
        RustRconBindingCreate(
            alias="north",
            host="localhost",
            password="test-only",
            allowed_qq_ids=["123"],
        ),
        None,
    )


def _target(service):
    snap = service.get_snapshot()
    return resolve_checkin_rcon_binding(
        snap.rust_rcon_bindings, snap.rust_checkin_rcon_binding_id
    )


async def test_delete_checks_saved_selection_before_reload(rcon, monkeypatch):
    bindings, players, service, _ = rcon
    with monkeypatch.context() as patch:
        patch.setattr(service, "reload", AsyncMock())
        await _select(players, 2)
        assert service.get_snapshot().rust_checkin_rcon_binding_id == 0
        with pytest.raises(HTTPException, match="积分与绑定") as exc:
            await bindings.delete_rust_rcon_binding(2, None)
        assert exc.value.status_code == 409
    await service.load()
    assert _target(service).alias == "west"
    await _select(players, 1)
    await bindings.delete_rust_rcon_binding(2, None)
    assert (await _create(bindings)).id > 2
    assert _target(service).alias == "east"
    with pytest.raises(HTTPException, match="不存在或未启用"):
        await _select(players, 2)


async def test_deleted_binding_in_old_snapshot_cannot_be_selected(rcon, monkeypatch):
    bindings, players, service, _ = rcon
    with monkeypatch.context() as patch:
        patch.setattr(service, "reload", AsyncMock())
        await bindings.delete_rust_rcon_binding(1, None)
        assert _target(service).alias == "east"
        with pytest.raises(HTTPException) as exc:
            await _select(players, 1, max_points=90)
        assert exc.value.status_code == 400
    await service.load()
    assert service.get_snapshot().rust_checkin_points_max == 10
    assert service.get_snapshot().rust_checkin_rcon_binding_id == 0
    assert _target(service).alias == "west"


async def test_explicit_auto_mode_allows_delete_and_follows_lowest_enabled_id(rcon):
    bindings, players, service, _ = rcon
    await _select(players, 1)
    await _select(players, 0)
    await bindings.delete_rust_rcon_binding(1, None)
    await _create(bindings)
    assert service.get_snapshot().rust_checkin_rcon_binding_id == 0
    assert _target(service).alias == "west"


async def test_disabling_selected_server_neither_reassigns_nor_allows_delete(rcon):
    bindings, players, service, _ = rcon
    await _select(players, 1)
    await bindings.update_rust_rcon_binding(
        1, RustRconBindingUpdate(enabled=False), None
    )
    assert service.get_snapshot().rust_checkin_rcon_binding_id == 1
    assert _target(service) is None
    with pytest.raises(HTTPException, match="积分与绑定"):
        await bindings.delete_rust_rcon_binding(1, None)
    with pytest.raises(HTTPException, match="不存在或未启用"):
        await _select(players, 1)
    await _select(players, 2)
    assert _target(service).alias == "west"


async def test_legacy_missing_selection_is_not_inherited_on_create(rcon):
    from shared.db.models import SystemSetting

    bindings, players, service, factory = rcon
    async with factory.begin() as db:
        await db.merge(SystemSetting(key=CHECKIN_RCON_BINDING_KEY, value="3"))
    created = await _create(bindings)
    assert created.id != 3
    assert service.get_snapshot().rust_checkin_rcon_binding_id == 3
    assert _target(service) is None
    await _select(players, created.id)
    assert _target(service).alias == "north"
