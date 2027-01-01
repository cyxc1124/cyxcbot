"""Tests for ConfigService.load() query consolidation and reload single-flight."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import nonebot
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.config.types import AppConfigSnapshot


def _shared_sqlite_url() -> str:
    db_id = uuid.uuid4().hex
    return f"sqlite+aiosqlite:///file:{db_id}?mode=memory&cache=shared&uri=true"


def _model_column_is_real(model_cls: type, attr: str) -> bool:
    column = getattr(model_cls, attr, None)
    return column is not None and not isinstance(column, MagicMock)


def _ensure_real_db_modules():
    existing = sys.modules.get("shared.db.models")
    if existing is not None and not isinstance(existing, MagicMock):
        user = getattr(existing, "User", None)
        if user is not None and not isinstance(user, MagicMock):
            from shared.config.service import ConfigService
            from shared.db.base import Model
            from shared.db.models import (
                DynamicTarget,
                DynamicTargetGroup,
                DynamicTargetUser,
                LiveTarget,
                LiveTargetGroup,
                LiveTargetUser,
                SystemSetting,
            )

            if _model_column_is_real(DynamicTarget, "uid") and _model_column_is_real(
                LiveTarget, "room_id"
            ):
                return (
                    ConfigService,
                    Model,
                    DynamicTarget,
                    DynamicTargetGroup,
                    DynamicTargetUser,
                    LiveTarget,
                    LiveTargetGroup,
                    LiveTargetUser,
                    SystemSetting,
                )

    for name in (
        "shared.config.service",
        "shared.db.models",
        "shared.db.base",
        "nonebot_plugin_orm",
    ):
        sys.modules.pop(name, None)

    os.environ["SQLALCHEMY_DATABASE_URL"] = _shared_sqlite_url()
    try:
        nonebot.get_driver()
    except ValueError:
        nonebot.init(
            sqlalchemy_database_url=os.environ["SQLALCHEMY_DATABASE_URL"],
            alembic_startup_check=False,
        )
    if "nonebot_plugin_orm" not in sys.modules:
        nonebot.load_plugin("nonebot_plugin_orm")

    import shared.db.base  # noqa: F401 — register ORM metadata
    from shared.config.service import ConfigService
    from shared.db.base import Model
    from shared.db.models import (
        DynamicTarget,
        DynamicTargetGroup,
        DynamicTargetUser,
        LiveTarget,
        LiveTargetGroup,
        LiveTargetUser,
        SystemSetting,
    )

    return (
        ConfigService,
        Model,
        DynamicTarget,
        DynamicTargetGroup,
        DynamicTargetUser,
        LiveTarget,
        LiveTargetGroup,
        LiveTargetUser,
        SystemSetting,
    )


def _attach_select_counter(engine) -> tuple[dict[str, int], Callable[[], None]]:
    counter = {"select": 0}

    def _before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        if statement.lstrip().upper().startswith("SELECT"):
            counter["select"] += 1

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)

    def cleanup() -> None:
        event.remove(
            engine.sync_engine, "before_cursor_execute", _before_cursor_execute
        )

    return counter, cleanup


@pytest.fixture
async def db_context():
    (
        ConfigService,
        Model,
        DynamicTarget,
        DynamicTargetGroup,
        DynamicTargetUser,
        LiveTarget,
        LiveTargetGroup,
        LiveTargetUser,
        SystemSetting,
    ) = _ensure_real_db_modules()

    engine = create_async_engine(_shared_sqlite_url())
    async with engine.begin() as conn:
        await conn.run_sync(Model.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield (
            engine,
            factory,
            ConfigService,
            DynamicTarget,
            DynamicTargetGroup,
            DynamicTargetUser,
            LiveTarget,
            LiveTargetGroup,
            LiveTargetUser,
            SystemSetting,
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_group_and_friend_first_display_patches_share_a_new_key(
    tmp_path, monkeypatch
):
    ConfigService, Model, *_, SystemSetting = _ensure_real_db_modules()
    from admin.api.v1 import groups, private
    from admin.schemas.status_check import StatusCheckDisplayUpdateRequest

    # 两个页面使用各自的事务和连接。旧逻辑在 INSERT 前可能同时查到缺失行。
    missing = asyncio.Barrier(2)

    class DisplaySession(AsyncSession):
        async def get(self, entity, ident, **kwargs):
            row = await super().get(entity, ident, **kwargs)
            if (
                entity is SystemSetting
                and ident == "status_check_show_uptime"
                and row is None
            ):
                await missing.wait()
            return row

    async def empty_roster():
        return [], "ok"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'display.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Model.metadata.create_all)
        factory = async_sessionmaker(engine, class_=DisplaySession)
        monkeypatch.setattr("shared.config.service.get_session", factory)
        service = ConfigService()
        for module in (groups, private):
            monkeypatch.setattr(module, "get_config_service", lambda: service)
        monkeypatch.setattr(groups, "get_group_list_with_status", empty_roster)
        monkeypatch.setattr(private, "get_friend_list_with_availability", empty_roster)
        patch = StatusCheckDisplayUpdateRequest(show_uptime=False)
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                groups.update_status_display(patch, None),
                private.update_status_display(patch, None),
            )
        for result in results:
            assert result.display.show_uptime is False
            assert result.display.show_memory is True
            assert result.revision == 0
        async with AsyncSession(engine) as session:
            uptime = await session.get(SystemSetting, "status_check_show_uptime")
            assert uptime is not None and uptime.value == "false"
            assert await session.get(SystemSetting, "status_check_show_memory") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_status_revisions_are_checked_in_the_write_transaction(
    db_context, monkeypatch
):
    from shared.status_check_policy import StatusPolicyConflict

    _, factory, ConfigService, *_ = db_context
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    first, stale = ConfigService(), ConfigService()
    await first.set_settings(
        {"status_check_enabled_group_ids": '["1002"]'},
        status_revision=("group", 0),
    )
    with pytest.raises(StatusPolicyConflict):
        await stale.set_settings(
            {
                "status_check_enabled_group_ids": '["1001","1002"]',
                "status_check_group_restrict": "false",
            },
            status_revision=("group", 0),
        )
    await stale.set_settings(
        {"status_check_private_restrict": "false"}, status_revision=("private", 0)
    )
    await stale.set_settings({"status_check_show_memory": "false"})
    restored = await ConfigService().load()
    assert restored.status_check_group_revision == 1
    assert restored.status_check_private_revision == 1
    assert restored.status_check_group_restrict is True
    assert restored.status_check_enabled_group_ids == ["1002"]
    assert restored.status_check_private_restrict is False
    assert restored.status_check_show_memory is False


@pytest.mark.asyncio
async def test_logging_settings_persist_and_restore(db_context, monkeypatch):
    from nonebot.log import logger

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.logging import levels

    _, factory, ConfigService, *_ = db_context
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("LOG_FILE_LEVEL", "ERROR")
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(levels, "_file_level_no", levels._file_level_no)
    previous_extra = dict(logger._core.extra)
    service = ConfigService()
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    service.register_reload_callback(levels.on_config_reload)
    try:
        snapshot = await service.load()
        assert (snapshot.log_level, snapshot.log_file_level) == ("WARNING", "ERROR")

        response = await settings_api.update_settings(
            SettingsUpdateRequest(log_level="DEBUG", log_file_level="CRITICAL"), None
        )
        assert (response.log_level, response.log_file_level) == ("DEBUG", "CRITICAL")
        assert logger._core.extra["nonebot_log_level"] == "DEBUG"
        assert levels._file_level_no == logger.level("CRITICAL").no
        assert await service.get_setting("log_level") == "DEBUG"
        assert await service.get_setting("log_file_level") == "CRITICAL"

        await settings_api.update_settings(
            SettingsUpdateRequest(log_level="ERROR"), None
        )
        assert service.get_snapshot().log_file_level == "CRITICAL"

        monkeypatch.setenv("LOG_LEVEL", "INFO")
        monkeypatch.setenv("LOG_FILE_LEVEL", "INFO")
        restored = await ConfigService().load()
        assert (restored.log_level, restored.log_file_level) == ("ERROR", "CRITICAL")
        await levels.on_config_reload(restored)
        assert logger._core.extra["nonebot_log_level"] == "ERROR"
        assert levels._file_level_no == logger.level("CRITICAL").no
    finally:
        logger.configure(extra=previous_extra)


@pytest.mark.asyncio
async def test_logging_settings_api_validation_and_permissions(db_context, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from admin.api.v1 import settings as settings_api
    from admin.deps import get_current_user, require_setup_complete

    _, factory, ConfigService, *_ = db_context
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    service = ConfigService()
    await service.load()
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    reload = AsyncMock()
    service.register_reload_callback(reload)
    app = FastAPI()
    app.include_router(settings_api.router)
    app.dependency_overrides[require_setup_complete] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (
            await client.patch("/settings", json={"log_level": "DEBUG"})
        ).status_code == 401
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            is_admin=False
        )
        assert (
            await client.patch("/settings", json={"log_level": "DEBUG"})
        ).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            is_admin=True
        )
        for body in (
            {"log_level": "INVALID"},
            {"log_file_level": "debug"},
            {"log_level": 10},
        ):
            assert (await client.patch("/settings", json=body)).status_code == 422
        reload.assert_not_awaited()
        assert await service.get_setting("log_level") is None
        assert await service.get_setting("log_file_level") is None
        result = await client.patch(
            "/settings", json={"log_level": "TRACE", "log_file_level": "WARNING"}
        )
        assert result.status_code == 200
        assert result.json()["log_level"] == "TRACE"
        assert result.json()["log_file_level"] == "WARNING"
        reload.assert_awaited_once()


@pytest.mark.asyncio
async def test_log_reload_registered_when_initial_db_load_fails(
    db_context, monkeypatch
):
    from unittest.mock import AsyncMock

    from admin import startup
    from shared.logging.levels import on_config_reload

    _, _, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_config_service", lambda: service)
    monkeypatch.setattr(
        service, "load", AsyncMock(side_effect=RuntimeError("DB unavailable"))
    )

    await startup.init_shared_services()

    assert on_config_reload in service._reload_callbacks


async def _seed_targets(
    factory: async_sessionmaker[AsyncSession],
    *,
    DynamicTarget: type,
    DynamicTargetGroup: type,
    DynamicTargetUser: type,
    LiveTarget: type,
    LiveTargetGroup: type,
    LiveTargetUser: type,
    count: int,
) -> None:
    async with factory() as session:
        async with session.begin():
            for i in range(count):
                uid = f"d{i:04d}"
                room_id = str(1000 + i)
                enabled = i % 5 != 0
                dynamic = DynamicTarget(
                    uid=uid,
                    enabled=enabled,
                    at_all=bool(i % 2),
                )
                live = LiveTarget(
                    room_id=room_id,
                    enabled=enabled,
                    at_all=bool(i % 3),
                )
                session.add(dynamic)
                session.add(live)
                await session.flush()
                session.add(
                    DynamicTargetGroup(
                        dynamic_target_id=dynamic.id,
                        group_id=f"g{i % 3}",
                    )
                )
                session.add(
                    DynamicTargetUser(
                        dynamic_target_id=dynamic.id,
                        user_id=f"u{i % 4}",
                    )
                )
                session.add(
                    LiveTargetGroup(
                        live_target_id=live.id,
                        group_id=f"g{i % 3}",
                    )
                )
                session.add(
                    LiveTargetUser(
                        live_target_id=live.id,
                        user_id=f"u{i % 4}",
                    )
                )


@pytest.mark.asyncio
async def test_config_load_uses_few_select_queries_with_many_targets(
    db_context: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        engine,
        factory,
        ConfigService,
        DynamicTarget,
        DynamicTargetGroup,
        DynamicTargetUser,
        LiveTarget,
        LiveTargetGroup,
        LiveTargetUser,
        _,
    ) = db_context

    await _seed_targets(
        factory,
        DynamicTarget=DynamicTarget,
        DynamicTargetGroup=DynamicTargetGroup,
        DynamicTargetUser=DynamicTargetUser,
        LiveTarget=LiveTarget,
        LiveTargetGroup=LiveTargetGroup,
        LiveTargetUser=LiveTargetUser,
        count=120,
    )

    monkeypatch.setattr(
        "shared.config.service.get_session",
        lambda: factory(),
    )
    monkeypatch.setattr(
        "shared.config.service.apply_nonebot_superusers",
        lambda _users: None,
    )

    counter, cleanup = _attach_select_counter(engine)
    try:
        service = ConfigService()
        snapshot = await service.load()
    finally:
        cleanup()

    enabled_count = 120 - (120 // 5)
    assert len(snapshot.dynamic_monitor_mapping) == enabled_count
    assert len(snapshot.live_monitor_mapping) == enabled_count
    # settings + dynamic (+ groups/users selectinload) + live enabled
    # (+ groups/users selectinload) + x enabled (+ groups/users selectinload)
    # + bilibili/douyin link parser + rust rcon (+ custom commands)
    assert counter["select"] <= 18


@pytest.mark.asyncio
async def test_config_load_derives_subscription_mappings_from_all_targets(
    db_context: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        _,
        factory,
        ConfigService,
        DynamicTarget,
        DynamicTargetGroup,
        DynamicTargetUser,
        *_,
    ) = db_context

    async with factory() as session:
        async with session.begin():
            enabled = DynamicTarget(uid="111", enabled=True, at_all=True)
            disabled = DynamicTarget(uid="222", enabled=False, at_all=False)
            session.add(enabled)
            session.add(disabled)
            await session.flush()
            session.add(DynamicTargetGroup(dynamic_target_id=enabled.id, group_id="g1"))
            session.add(
                DynamicTargetGroup(dynamic_target_id=disabled.id, group_id="g2")
            )
            session.add(DynamicTargetUser(dynamic_target_id=enabled.id, user_id="u1"))

    monkeypatch.setattr(
        "shared.config.service.get_session",
        lambda: factory(),
    )
    monkeypatch.setattr(
        "shared.config.service.apply_nonebot_superusers",
        lambda _users: None,
    )

    service = ConfigService()
    snapshot = await service.load()

    assert snapshot.dynamic_monitor_mapping == {"111": ["g1"]}
    assert snapshot.dynamic_subscription_mapping == {"111": ["g1"], "222": ["g2"]}
    assert snapshot.dynamic_subscription_user_mapping == {"111": ["u1"]}
    assert snapshot.dynamic_at_all == {"111": True}


@pytest.mark.asyncio
async def test_reload_single_flight_coalesces_concurrent_calls() -> None:
    from shared.config.service import ConfigService

    svc = ConfigService.get_instance()
    svc._reload_callbacks.clear()
    load_calls = 0
    snapshot = AppConfigSnapshot()

    async def slow_load() -> AppConfigSnapshot:
        nonlocal load_calls
        load_calls += 1
        await asyncio.sleep(0.05)
        return snapshot

    svc.load = slow_load  # type: ignore[method-assign]

    first, second, third = await asyncio.gather(
        svc.reload(),
        svc.reload(),
        svc.reload(),
    )

    assert 1 <= load_calls <= 2
    assert first is snapshot
    assert second is snapshot
    assert third is snapshot


@pytest.mark.asyncio
async def test_reload_during_callbacks_schedules_trailing_load() -> None:
    """Reload requested after load() but before callbacks finish must re-read DB."""
    from shared.config.service import ConfigService

    svc = ConfigService.get_instance()
    svc._reload_callbacks.clear()
    load_calls = 0
    stale = AppConfigSnapshot(dynamic_monitor_mapping={"a": ["g1"]})
    fresh = AppConfigSnapshot(dynamic_monitor_mapping={"b": ["g2"]})
    callback_started = asyncio.Event()
    callback_release = asyncio.Event()

    async def load_once_then_fresh() -> AppConfigSnapshot:
        nonlocal load_calls
        load_calls += 1
        return stale if load_calls == 1 else fresh

    async def slow_callback(_snapshot: AppConfigSnapshot) -> None:
        callback_started.set()
        await callback_release.wait()

    svc.load = load_once_then_fresh  # type: ignore[method-assign]
    svc.register_reload_callback(slow_callback)

    first_task = asyncio.create_task(svc.reload())
    await callback_started.wait()
    second_task = asyncio.create_task(svc.reload())
    await asyncio.sleep(0.01)
    callback_release.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)

    assert load_calls == 2
    assert first_result.dynamic_monitor_mapping == {"b": ["g2"]}
    assert second_result.dynamic_monitor_mapping == {"b": ["g2"]}


@pytest.mark.asyncio
async def test_reload_single_flight_runs_again_after_previous_completes() -> None:
    from shared.config.service import ConfigService

    svc = ConfigService.get_instance()
    svc._reload_callbacks.clear()
    load_calls = 0
    snapshot = AppConfigSnapshot()

    async def counting_load() -> AppConfigSnapshot:
        nonlocal load_calls
        load_calls += 1
        return snapshot

    svc.load = counting_load  # type: ignore[method-assign]

    await svc.reload()
    await svc.reload()

    assert load_calls == 2


@pytest.mark.asyncio
async def test_reload_survives_caller_cancellation() -> None:
    """One cancelled waiter must not abort the shared reload for others."""
    from shared.config.service import ConfigService

    svc = ConfigService.get_instance()
    svc._reload_callbacks.clear()
    load_calls = 0
    snapshot = AppConfigSnapshot(dynamic_monitor_mapping={"ok": ["g1"]})
    callback_started = asyncio.Event()
    callback_release = asyncio.Event()

    async def counting_load() -> AppConfigSnapshot:
        nonlocal load_calls
        load_calls += 1
        svc._snapshot = snapshot
        return snapshot

    async def slow_callback(_snapshot: AppConfigSnapshot) -> None:
        callback_started.set()
        await callback_release.wait()

    svc.load = counting_load  # type: ignore[method-assign]
    svc.register_reload_callback(slow_callback)

    leader = asyncio.create_task(svc.reload())
    await callback_started.wait()

    cancelled_waiter = asyncio.create_task(svc.reload())
    await asyncio.sleep(0.01)
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter

    assert not leader.done()
    callback_release.set()
    result = await leader

    assert result.dynamic_monitor_mapping == {"ok": ["g1"]}
    assert svc.snapshot.dynamic_monitor_mapping == {"ok": ["g1"]}
    # coalesced caller may set _reload_pending before cancel → at most one extra load
    assert 1 <= load_calls <= 2


@pytest.mark.asyncio
async def test_shielded_shared_task_not_cancelled_by_waiter() -> None:
    """Direct shield await on the shared task survives waiter cancellation."""
    from shared.config.service import ConfigService

    svc = ConfigService.get_instance()
    svc._reload_callbacks.clear()
    load_calls = 0
    snapshot = AppConfigSnapshot()
    callback_started = asyncio.Event()
    callback_release = asyncio.Event()

    async def counting_load() -> AppConfigSnapshot:
        nonlocal load_calls
        load_calls += 1
        svc._snapshot = snapshot
        return snapshot

    async def slow_callback(_snapshot: AppConfigSnapshot) -> None:
        callback_started.set()
        await callback_release.wait()

    svc.load = counting_load  # type: ignore[method-assign]
    svc.register_reload_callback(slow_callback)

    leader = asyncio.create_task(svc.reload())
    await callback_started.wait()
    async with svc._reload_lock:
        shared = svc._reload_task
    assert shared is not None

    async def wait_shielded() -> None:
        await asyncio.shield(shared)

    cancelled_waiter = asyncio.create_task(wait_shielded())
    await asyncio.sleep(0.01)
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter

    assert not shared.cancelled()
    assert not shared.done()
    callback_release.set()
    await leader
    assert load_calls == 1


@pytest.mark.asyncio
async def test_ai_image_key_is_encrypted_write_only_and_clearable(
    db_context, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    await service.load()
    key = "sk-test-only-never-a-real-key"
    response = await settings_api.update_settings(
        SettingsUpdateRequest(ai_image_openai_api_key=key), None
    )
    assert response.ai_image_openai_api_key.configured
    assert response.ai_image_openai_api_key.preview is None
    assert key not in response.model_dump_json()
    assert key not in repr(service.get_snapshot())
    assert service.get_snapshot().ai_image_openai_api_key == key
    async with factory() as session:
        row = await session.get(SystemSetting, "ai_image_openai_api_key_encrypted")
        assert row.value and row.value != key
    await settings_api.update_settings(SettingsUpdateRequest(log_level="DEBUG"), None)
    assert service.get_snapshot().ai_image_openai_api_key == key
    with pytest.raises(HTTPException):
        await settings_api.update_settings(
            SettingsUpdateRequest(ai_image_openai_api_key="bad\nkey"), None
        )
    cleared = await settings_api.update_settings(
        SettingsUpdateRequest(ai_image_openai_api_key=""), None
    )
    assert not cleared.ai_image_openai_api_key.configured
    assert not service.get_snapshot().ai_image_openai_api_key


@pytest.mark.asyncio
async def test_ai_image_sources_and_vision_providers_round_trip(
    db_context, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import ai_image as ai_image_api
    from admin.api.v1 import settings as settings_api
    from admin.schemas.ai_image import VisionProviderCreate, VisionProviderPatch
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(ai_image_api, "get_config_service", lambda: service)
    await service.load()
    defaults = await settings_api.get_settings(None)
    assert defaults.ai_image_local_c2pa_enabled
    assert defaults.ai_image_openai_c2pa_enabled
    assert defaults.ai_image_openai_synthid_enabled
    assert defaults.ai_image_vision_enabled
    assert defaults.ai_image_vision_providers == []
    assert (defaults.ai_image_cache_enabled, defaults.ai_image_cache_max_entries) == (
        True,
        500,
    )

    sources = await settings_api.update_settings(
        SettingsUpdateRequest(
            ai_image_local_c2pa_enabled=False,
            ai_image_openai_synthid_enabled=False,
            ai_image_cache_enabled=False,
            ai_image_cache_max_entries=120,
            ai_image_vision_enabled=False,
        ),
        None,
    )
    assert not sources.ai_image_local_c2pa_enabled
    assert not sources.ai_image_vision_enabled
    assert not service.get_snapshot().ai_image_vision_enabled
    assert sources.ai_image_openai_c2pa_enabled
    assert not sources.ai_image_openai_synthid_enabled
    snapshot = service.get_snapshot()
    assert (snapshot.ai_image_cache_enabled, snapshot.ai_image_cache_max_entries) == (
        False,
        120,
    )
    # 库中的越界值读取时收回到 1–10000，非数字回到默认值。
    for stored, loaded in (("0", 1), ("999999", 10000), ("abc", 500)):
        await service.set_settings({"ai_image_cache_max_entries": stored})
        assert (await service.load()).ai_image_cache_max_entries == loaded

    async def create(**fields):
        return await ai_image_api.create_vision_provider(
            VisionProviderCreate(**fields), None
        )

    async def update(provider_id, **fields):
        return await ai_image_api.update_vision_provider(
            VisionProviderPatch(**fields), None, provider_id
        )

    key = "sk-vision-test-only-never-a-real-key"
    created = await create(name="GPT", api_type="openai", model="gpt-test", api_key=key)
    gpt_id = created.id
    claude = await create(
        name="Claude",
        api_type="anthropic",
        base_url=" https://gateway.test/anthropic/ ",
        model="claude-test",
    )
    assert [p.name for p in claude.providers] == ["GPT", "Claude"]
    gpt, saved_claude = claude.providers
    assert gpt.api_key_configured and not saved_claude.api_key_configured
    assert (saved_claude.base_url, saved_claude.proxy_id) == (
        "https://gateway.test/anthropic",
        "",
    )
    assert key not in claude.model_dump_json()
    snapshot = service.get_snapshot()
    assert snapshot.ai_image_vision_providers[0].api_key == key
    assert snapshot.ai_image_vision_providers[0].endpoint == "https://api.openai.com/v1"
    assert key not in repr(snapshot)
    async with factory() as session:
        row = await session.get(SystemSetting, "ai_image_vision_providers")
        assert key not in row.value

    # 单独保存一个供应商：只改传入的字段，其他供应商与密钥保持不变。
    renamed = await update(gpt_id, name="GPT-4o", enabled=False, api_key=None)
    assert [(p.name, p.enabled) for p in renamed.providers] == [
        ("GPT-4o", False),
        ("Claude", True),
    ]
    assert renamed.id == gpt_id
    assert service.get_snapshot().ai_image_vision_providers[0].api_key == key

    # 已存密钥不可读回，换地址或类型时必须重填，避免被发往新地址。
    for change in (
        {"base_url": "https://other.test/v1"},
        {"api_type": "anthropic"},
    ):
        with pytest.raises(HTTPException) as error:
            await update(gpt_id, **change)
        assert error.value.status_code == 400
        assert "重新填写 API Key" in error.value.detail
    moved = await update(
        gpt_id, base_url="https://other.test/v1", api_key="sk-new-test-only"
    )
    assert moved.providers[0].base_url == "https://other.test/v1"
    assert service.get_snapshot().ai_image_vision_providers[0].api_key == (
        "sk-new-test-only"
    )
    cleared_key = await update(gpt_id, api_key="")
    assert not cleared_key.providers[0].api_key_configured

    for invalid in (
        {"base_url": "ftp://gateway.test"},
        {"base_url": "https://user:pass@gateway.test"},
        {"base_url": "https://gateway.test/v1?key=1"},
        {"name": "claude"},
        {"name": " "},
        {"model": "bad model"},
        {"api_key": "bad key"},
    ):
        with pytest.raises(HTTPException) as error:
            await update(gpt_id, **invalid)
        assert error.value.status_code == 400
    with pytest.raises(HTTPException) as error:
        await update("missing", name="X")
    assert error.value.status_code == 404
    assert service.get_snapshot().ai_image_vision_providers[0].name == "GPT-4o"

    # 不限制供应商数量；费用和耗时只随启用的数量增长。
    for index in range(10):
        await create(name=f"P{index}", api_type="openai", model="m")
    assert len(service.get_snapshot().ai_image_vision_providers) == 12

    remaining = await ai_image_api.delete_vision_provider(None, gpt_id)
    assert gpt_id not in [p.id for p in remaining.providers]
    assert len(remaining.providers) == 11
    with pytest.raises(HTTPException) as error:
        await ai_image_api.delete_vision_provider(None, gpt_id)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_shared_proxies_are_chosen_per_feature_and_protected_from_deletion(
    db_context, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import ai_image as ai_image_api
    from admin.api.v1 import proxies as proxies_api
    from admin.api.v1 import settings as settings_api
    from admin.schemas.ai_image import VisionProviderCreate, VisionProviderPatch
    from admin.schemas.proxies import ProxyCreate, ProxyPatch
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    for module in (ai_image_api, proxies_api, settings_api):
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    await service.load()
    assert (await settings_api.get_settings(None)).proxies == []
    assert service.get_snapshot().x_proxy.to_url() is None

    password = "proxy-pass-test-only"
    created = await proxies_api.create_proxy(
        ProxyCreate(
            name="香港",
            scheme="socks5",
            host=" hk.proxy.test ",
            port=1080,
            username="user",
            password=password,
        ),
        None,
    )
    hk_id = created.id
    (hk,) = created.proxies
    assert (hk.host, hk.port, hk.password_configured) == ("hk.proxy.test", 1080, True)
    assert password not in created.model_dump_json()
    async with factory() as session:
        row = await session.get(SystemSetting, "proxies")
        assert password not in row.value
    second = await proxies_api.create_proxy(
        ProxyCreate(name="本地", scheme="http", host="127.0.0.1", port=7890), None
    )
    local_id = second.id

    # 各功能分别选择代理；未知代理被拒绝。
    chosen = await settings_api.update_settings(
        SettingsUpdateRequest(x_proxy_id=hk_id, ai_image_openai_proxy_id=local_id),
        None,
    )
    assert (chosen.x_proxy_id, chosen.ai_image_openai_proxy_id) == (hk_id, local_id)
    snapshot = service.get_snapshot()
    assert snapshot.x_proxy.to_url() == (f"socks5://user:{password}@hk.proxy.test:1080")
    assert snapshot.ai_image_openai_proxy.to_url() == "http://127.0.0.1:7890"
    assert password not in repr(snapshot)
    with pytest.raises(HTTPException) as error:
        await settings_api.update_settings(
            SettingsUpdateRequest(x_proxy_id="missing"), None
        )
    assert error.value.status_code == 400

    vision = await ai_image_api.create_vision_provider(
        VisionProviderCreate(
            name="GPT", api_type="openai", model="gpt-test", proxy_id=hk_id
        ),
        None,
    )
    provider = service.get_snapshot().ai_image_vision_providers[0]
    assert service.get_snapshot().proxy(provider.proxy_id).host == "hk.proxy.test"
    with pytest.raises(HTTPException) as error:
        await ai_image_api.update_vision_provider(
            VisionProviderPatch(proxy_id="missing"), None, vision.id
        )
    assert error.value.status_code == 400

    # 保留密码只适用于原主机；换主机必须重填，避免把密码发往新地址。
    renamed = await proxies_api.update_proxy(
        ProxyPatch(name="香港 2", port=1081), None, hk_id
    )
    assert renamed.proxies[0].password_configured
    with pytest.raises(HTTPException) as error:
        await proxies_api.update_proxy(ProxyPatch(host="other.test"), None, hk_id)
    assert "重新填写密码" in error.value.detail
    for invalid in (
        {"name": "本地"},
        {"host": "socks5://hk.proxy.test"},
        {"host": "::1"},
        {"port": 0},
        {"port": 70000},
    ):
        with pytest.raises(HTTPException) as error:
            await proxies_api.update_proxy(ProxyPatch(**invalid), None, hk_id)
        assert error.value.status_code == 400

    # 仍被使用的代理不能删除，提示列出所有使用者。
    with pytest.raises(HTTPException) as error:
        await proxies_api.delete_proxy(None, hk_id)
    assert error.value.status_code == 409
    assert "X（推文订阅、链接解析）" in error.value.detail
    assert "视觉模型「GPT」" in error.value.detail
    await settings_api.update_settings(SettingsUpdateRequest(x_proxy_id=""), None)
    await ai_image_api.update_vision_provider(
        VisionProviderPatch(proxy_id=""), None, vision.id
    )
    remaining = await proxies_api.delete_proxy(None, hk_id)
    assert [proxy.id for proxy in remaining.proxies] == [local_id]
    assert service.get_snapshot().x_proxy.to_url() is None
    with pytest.raises(HTTPException) as error:
        await proxies_api.delete_proxy(None, hk_id)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_concurrent_vision_provider_saves_keep_each_other(
    db_context, monkeypatch
):
    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    await service.load()

    ids = await asyncio.gather(
        *(
            service.upsert_vision_provider(
                None, {"name": f"并发{index}", "api_type": "openai", "model": "m"}
            )
            for index in range(5)
        )
    )
    saved = service.get_snapshot().ai_image_vision_providers
    assert sorted(provider.id for provider in saved) == sorted(ids)
    assert len({provider.name for provider in saved}) == 5


@pytest.mark.asyncio
async def test_proxy_selection_cannot_slip_past_proxy_deletion(db_context, monkeypatch):
    from shared.config.ai_image import VISION_PROVIDERS_KEY
    from shared.config.proxies import X_PROXY_KEY

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    await service.load()
    proxy_id = await service.upsert_proxy(
        None, {"name": "待删", "scheme": "http", "host": "127.0.0.1", "port": 7890}
    )

    # 让删除停在功能引用检查之后、真正删除之前，此时另一请求选用该代理。
    reached, release = asyncio.Event(), asyncio.Event()
    read_setting = service.get_setting

    async def paused_read(key):
        if key == VISION_PROVIDERS_KEY:
            reached.set()
            await release.wait()
        return await read_setting(key)

    monkeypatch.setattr(service, "get_setting", paused_read)
    removal = asyncio.create_task(service.remove_proxy(proxy_id))
    await reached.wait()
    selection = asyncio.create_task(
        service.set_settings_with_proxy_check({X_PROXY_KEY: proxy_id})
    )
    done, _ = await asyncio.wait({selection}, timeout=0.2)
    assert not done
    release.set()
    await removal
    with pytest.raises(ValueError, match="所选代理不存在"):
        await selection
    assert service.get_snapshot().proxies == ()
    assert await read_setting(X_PROXY_KEY) != proxy_id


@pytest.mark.asyncio
async def test_official_settings_permissions_and_friend_cache_round_trip(
    db_context, monkeypatch
):
    from fastapi import HTTPException
    from sqlalchemy import select

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.adapter import sessions
    from shared.config.nonebot_superusers import apply_nonebot_superusers
    from shared.db.models import OfficialQQSession

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(nonebot.get_driver().config, "superusers", set())
    assert not (await service.load()).official_qq_use_websocket
    users = ["12345", "USER_OPENID_123"]
    updated = await settings_api.update_settings(
        SettingsUpdateRequest(
            nonebot_superusers=users,
            status_check_allowed_qq=users,
            official_qq_app_id="test-app",
            official_qq_app_secret="test-only-app-secret",
        ),
        None,
    )
    assert updated.nonebot_superusers == users
    assert updated.status_check_allowed_qq == users
    assert updated.official_qq.secret.configured
    assert "test-only-app-secret" not in updated.model_dump_json()
    assert service.get_snapshot().official_qq_app_secret == "test-only-app-secret"
    apply_nonebot_superusers(service.get_snapshot().nonebot_superusers)
    assert nonebot.get_driver().config.superusers == set(users)
    async with factory() as session:
        stored = await session.get(SystemSetting, "official_qq_app_secret_encrypted")
        assert stored.value and stored.value != "test-only-app-secret"
    with pytest.raises(HTTPException) as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(nonebot_superusers=["invalid id!"]), None
        )
    assert exc.value.status_code == 400
    assert service.get_snapshot().nonebot_superusers == users

    monkeypatch.setattr(sessions, "_orm_session", lambda: factory())
    monkeypatch.setattr(sessions, "_session_model", lambda: OfficialQQSession)
    await sessions.upsert_session("USER_OPENID_123", "c2c")
    assert [row.openid for row in await sessions.list_sessions("c2c")] == [
        "USER_OPENID_123"
    ]
    await sessions.delete_session("USER_OPENID_123")
    async with factory() as session:
        assert not (await session.scalars(select(OfficialQQSession))).all()

    cleared = await settings_api.update_settings(
        SettingsUpdateRequest(official_qq_app_id="", official_qq_app_secret=""), None
    )
    assert not cleared.official_qq.secret.configured
    assert not service.get_snapshot().official_qq_app_secret


@pytest.mark.asyncio
async def test_bot_connections_endpoint_skips_bilibili_and_requires_admin(
    db_context, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from admin.api.v1 import connections as connections_api
    from admin.deps import get_current_user, require_setup_complete

    qq = {"connected": True, "bot_count": 1, "bots": [], "message": "已连接"}
    official = {"configured": False, "connected": False, "message": "未配置"}
    onebot_status = AsyncMock(return_value=qq)
    official_status = AsyncMock(return_value=official)
    full_status = AsyncMock(side_effect=AssertionError("must not check Bilibili"))
    monkeypatch.setattr(connections_api, "get_qq_connection_status", onebot_status)
    monkeypatch.setattr(
        connections_api, "get_official_qq_connection_status", official_status
    )
    monkeypatch.setattr(connections_api, "get_connections_status", full_status)
    app = FastAPI()
    app.include_router(connections_api.router)
    app.dependency_overrides[require_setup_complete] = lambda: None

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/connections/bots")).status_code == 401
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            is_admin=False
        )
        assert (await client.get("/connections/bots")).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            is_admin=True
        )
        response = await client.get("/connections/bots")

    assert response.status_code == 200
    assert response.json()["qq"] == qq
    assert response.json()["official_qq"]["configured"] is False
    assert "bilibili" not in response.json()
    onebot_status.assert_awaited_once_with(include_login_info=False)
    official_status.assert_awaited_once()
    full_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_connections_endpoint_does_not_probe_onebot_api(
    db_context, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from admin.api.v1 import connections as connections_api
    from admin.services import connection_status

    bot = SimpleNamespace(
        self_id="10001", call_api=AsyncMock(side_effect=AssertionError("no API probe"))
    )
    monkeypatch.setattr(connection_status, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(
        connections_api,
        "get_official_qq_connection_status",
        AsyncMock(
            return_value={"configured": False, "connected": False, "message": "未配置"}
        ),
    )

    result = await connections_api.bot_connections_status(None)

    assert result.qq.connected
    assert result.qq.bot_count == 1
    assert result.qq.message == "已连接 1 个 OneBot 实例"
    bot.call_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_onebot_status_keeps_login_info(db_context, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from admin.services import connection_status

    bot = SimpleNamespace(
        self_id="10001",
        call_api=AsyncMock(return_value={"user_id": 10001, "nickname": "示例机器人"}),
    )
    monkeypatch.setattr(connection_status, "iter_onebot_bots", lambda: [bot])

    result = await connection_status.get_qq_connection_status()

    assert result["bots"] == [{"qq": "10001", "nickname": "示例机器人"}]
    bot.call_api.assert_awaited_once_with("get_login_info")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "bot_ids", "connected"),
    [
        (True, ["old-app"], False),
        (False, ["current-app"], False),
        (True, ["current-app"], True),
        (True, [], False),
        (True, ["old-app", "current-app"], True),
    ],
)
async def test_official_connection_status_matches_configured_app(
    db_context, monkeypatch, configured, bot_ids, connected
):
    from types import SimpleNamespace

    from admin.services import connection_status

    snapshot = SimpleNamespace(
        official_qq_app_id="current-app",
        official_qq_app_secret_set=configured,
        official_qq_app_secret="test-only" if configured else "",
        official_qq_use_websocket=True,
    )
    monkeypatch.setattr(
        connection_status,
        "get_config_service",
        lambda: SimpleNamespace(get_snapshot=lambda: snapshot),
    )
    monkeypatch.setattr(
        connection_status,
        "iter_official_bots",
        lambda: [SimpleNamespace(self_id=bot_id) for bot_id in bot_ids],
    )

    result = await connection_status.get_official_qq_connection_status()

    assert result["connected"] is connected
    assert result["configured"] is configured


@pytest.mark.asyncio
async def test_official_sandbox_legacy_read_and_patch_compatibility(
    db_context, monkeypatch
):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from admin.services import connection_status

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(connection_status, "get_config_service", lambda: service)
    monkeypatch.setattr(connection_status, "iter_official_bots", lambda: [])
    await service.set_settings(
        {"official_qq_is_sandbox": "true", "official_qq_app_id": "existing-app"}
    )
    await service.load()
    callback = AsyncMock()
    service.register_reload_callback(callback)

    assert not (await settings_api.get_settings(None)).official_qq.is_sandbox
    assert not (await connection_status.get_official_qq_connection_status())[
        "is_sandbox"
    ]
    with pytest.raises(HTTPException, match="沙箱") as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(
                official_qq_is_sandbox=True, official_qq_app_id="must-not-save"
            ),
            None,
        )
    assert exc.value.status_code == 400
    assert service.get_snapshot().official_qq_app_id == "existing-app"
    callback.assert_not_awaited()
    async with factory() as session:
        assert (
            await session.get(SystemSetting, "official_qq_app_id")
        ).value == "existing-app"
        assert (
            await session.get(SystemSetting, "official_qq_is_sandbox")
        ).value == "true"

    updated = await settings_api.update_settings(
        SettingsUpdateRequest(official_qq_is_sandbox=False), None
    )
    assert not updated.official_qq.is_sandbox
    callback.assert_awaited_once()
    async with factory() as session:
        assert (
            await session.get(SystemSetting, "official_qq_is_sandbox")
        ).value == "false"


@pytest.mark.asyncio
async def test_settings_validates_aliases_with_proposed_prefixes(
    db_context, monkeypatch
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.load()
    aliases = {"live_status": {"triggers": ["/status"]}}
    with pytest.raises(HTTPException, match="触发词冲突") as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(command_aliases=aliases), None
        )
    assert exc.value.status_code == 400
    async with factory() as session:
        assert await session.get(SystemSetting, "command_aliases") is None

    saved = await settings_api.update_settings(
        SettingsUpdateRequest(
            command_aliases={"live_status": {"triggers": ["~status"]}},
            command_extra_prefixes=[],
        ),
        None,
    )
    assert saved.command_extra_prefixes == []
    with pytest.raises(HTTPException, match="触发词冲突"):
        await settings_api.update_settings(
            SettingsUpdateRequest(command_extra_prefixes=["~"]), None
        )
    async with factory() as session:
        assert (
            json.loads(
                (await session.get(SystemSetting, "command_extra_prefixes")).value
            )
            == []
        )
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(
            command_aliases={"live_status": {"triggers": ["~直播状态"]}},
            command_extra_prefixes=["~"],
        ),
        None,
    )
    assert saved.command_extra_prefixes == ["~"]
    assert saved.command_aliases["live_status"].triggers == ["~直播状态"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command_id", ["dynamic_extract", "group_special_title"])
async def test_settings_accepts_prefix_required_argument_alias(
    db_context, monkeypatch, command_id
):
    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.load()
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(command_aliases={command_id: {"triggers": ["/status"]}}),
        None,
    )
    assert saved.command_aliases[command_id].triggers == ["/status"]
    await service.load()
    assert service.get_snapshot().command_aliases[command_id].triggers == ["/status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("collision_kind", ["binding", "custom"])
async def test_prefix_only_patch_preserves_legacy_rcon_alias_collisions(
    db_context, monkeypatch, collision_kind
):
    import json

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    async with factory() as session, session.begin():
        binding = RustRconBinding(
            alias="status" if collision_kind == "binding" else "rcon1", host="localhost"
        )
        session.add(binding)
        await session.flush()
        if collision_kind == "custom":
            session.add(
                RustRconCustomCommand(
                    name="status", template="status", binding_id=binding.id
                )
            )
    await service.load()
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(command_extra_prefixes=[]), None
    )
    assert saved.command_extra_prefixes == []
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(
            command_aliases={"live_status": {"triggers": ["直播状态"]}}
        ),
        None,
    )
    assert saved.command_aliases["live_status"].triggers == ["直播状态"]
    async with factory() as session:
        assert (
            json.loads(
                (await session.get(SystemSetting, "command_extra_prefixes")).value
            )
            == []
        )
        assert await session.get(SystemSetting, "command_aliases") is not None


@pytest.mark.asyncio
async def test_settings_rejects_reverse_prefix_required_argument_overlap(
    db_context, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.load()
    aliases = {
        "status": {"enabled": False},
        "live_status": {"triggers": ["/status"]},
        "group_special_title": {"triggers": ["status"]},
    }
    with pytest.raises(HTTPException, match="触发词冲突") as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(command_aliases=aliases), None
        )
    assert exc.value.status_code == 400
    async with factory() as session:
        assert await session.get(SystemSetting, "command_aliases") is None
    aliases["group_special_title"]["enabled"] = False
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(command_aliases=aliases), None
    )
    assert saved.command_aliases["live_status"].triggers == ["/status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trigger,name,old_prefixes,new_prefixes,rejected",
    [
        ("status", "!status", [], ["!"], True),
        ("!status", "status", [], ["!"], True),
        ("status", "!!status", ["!"], ["!", "!!"], True),
        ("!rcon1 status", "rcon1", [], ["!"], True),
        ("con1 status", "rcon1", [], ["r"], True),
        # 只剥一层前缀。`!.status !status` 里的 `!status` 是参数，整句 `!.status` 才会与绑定重叠。
        ("!status", ".status", [], ["!", "."], False),
        ("!.status", ".status", [], ["!", "."], True),
        ("status", "!status", [], ["!", "!sta"], True),
        ("status", "!status", ["!"], [], False),
        ("status", "status", [], ["~"], True),
    ],
)
async def test_prefix_patch_rejects_new_inputs_in_either_chat_scope(
    db_context, monkeypatch, trigger, name, old_prefixes, new_prefixes, rejected
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.config.command_aliases import (
        normalize_command_aliases,
        serialize_command_aliases,
    )
    from shared.db.models import RustRconBinding

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    aliases = normalize_command_aliases({"status": {"triggers": [trigger]}})
    await service.set_settings(
        {
            "command_extra_prefixes": json.dumps(old_prefixes),
            "command_aliases": json.dumps(serialize_command_aliases(aliases)),
        }
    )
    async with factory() as session, session.begin():
        binding = RustRconBinding(alias=name, host="localhost")
        session.add(binding)
        await session.flush()
    await service.load()
    body = SettingsUpdateRequest(command_extra_prefixes=new_prefixes)
    if rejected:
        with pytest.raises(HTTPException, match="冲突") as exc:
            await settings_api.update_settings(body, None)
        assert exc.value.status_code == 400
    else:
        saved = await settings_api.update_settings(body, None)
        assert saved.command_extra_prefixes == new_prefixes
    async with factory() as session:
        assert json.loads(
            (await session.get(SystemSetting, "command_extra_prefixes")).value
        ) == (old_prefixes if rejected else new_prefixes)
    assert service.get_snapshot().command_extra_prefixes == (
        old_prefixes if rejected else new_prefixes
    )


@pytest.mark.asyncio
async def test_prefix_patch_rejects_new_private_extract_rcon_collision(
    db_context, monkeypatch
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.db.models import RustRconBinding

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.set_settings({"command_extra_prefixes": "[]"})
    async with factory() as session, session.begin():
        binding = RustRconBinding(
            alias="!提取1234567890",
            host="localhost",
        )
        session.add(binding)
        await session.flush()
    await service.load()
    with pytest.raises(HTTPException, match="冲突") as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(command_extra_prefixes=["!"]), None
        )
    assert exc.value.status_code == 400
    async with factory() as session:
        assert (
            json.loads(
                (await session.get(SystemSetting, "command_extra_prefixes")).value
            )
            == []
        )


@pytest.mark.asyncio
async def test_prefix_only_patch_preserves_legacy_group_only_custom_collision(
    db_context, monkeypatch
):
    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    await service.set_settings({"command_extra_prefixes": '["!"]'})
    async with factory() as session, session.begin():
        binding = RustRconBinding(alias="rcon1", host="localhost")
        session.add(binding)
        await session.flush()
        session.add(
            RustRconCustomCommand(
                name="!status", template="status", binding_id=binding.id
            )
        )
    await service.load()
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(command_extra_prefixes=[]), None
    )
    assert saved.command_extra_prefixes == []
    saved = await settings_api.update_settings(
        SettingsUpdateRequest(
            command_aliases={"live_status": {"triggers": ["直播状态"]}}
        ),
        None,
    )
    assert saved.command_aliases["live_status"].triggers == ["直播状态"]


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True], ids=["binding", "custom"])
@pytest.mark.parametrize(
    "cid,trigger,name,old_prefixes,new_prefixes,enabled,parent_enabled,rejected",
    [
        # $server status 和 $server list 的参数只由 RCON 处理。
        ("status", "status", "server", [], ["$"], True, True, False),
        ("live_monitor_list", "list", "server", [], ["$"], True, True, False),
        ("status", "$server status", "server", [], ["$"], True, True, True),
        ("ai_image_detect", "!Ai吗", "AI吗", [], ["!"], True, True, True),
        ("ai_image_detect", "!Ai吗", "AI吗", [], ["!"], False, True, False),
        ("status", "!status", "STATUS", [], ["!"], True, True, False),
        ("status", "status", "server", ["$"], [], True, True, False),
        ("status", "status", "server", ["$"], ["$"], True, True, False),
        ("rust_player_bind", "!bind", "bind", ["!"], ["!", "$"], True, True, False),
        ("rust_player_bind", "!bind", "bind", ["!", "!bin"], ["!"], True, True, True),
        ("live_monitor_list", "!list", "list", [], ["!"], True, True, True),
        ("live_status", "!live", "live", [], ["!"], True, True, True),
        ("dynamic_query_latest", "!latest", "latest", [], ["!"], True, True, True),
        ("dynamic_query_pinned", "!pinned", "pinned", [], ["!"], True, True, True),
        ("video_query_latest", "!video", "video", [], ["!"], True, True, True),
        ("group_special_title", "头衔", "!头衔", [], ["!"], True, True, True),
        ("rust_player_bind", "!bind", "bind", [], ["!"], True, True, True),
        ("rust_player_checkin", "!checkin", "checkin", [], ["!"], True, True, True),
        ("rust_player_points", "!points", "points", [], ["!"], True, True, True),
        ("rust_player_shop_list", "!items", "items", [], ["!"], True, True, True),
        ("rust_player_shop_redeem", "!redeem", "redeem", [], ["!"], True, True, True),
        ("live_monitor_list", "list", "!list", [], ["!"], True, True, True),
        ("live_monitor_list", "!list", "list", ["!"], ["!"], True, True, False),
        ("live_monitor_list", "!list", "list", ["!"], [], True, True, False),
        ("rust_player_bind", "!bind", "bind", [], ["!", "!bin"], True, True, False),
        ("rust_player_bind", "!bind", ".bind", [], ["!", "."], True, True, False),
        ("live_monitor_list", "!list", "list", [], ["!"], False, True, False),
        ("live_monitor_list", "!list", "list", [], ["!"], True, False, False),
    ],
)
async def test_prefix_patch_compares_group_rcon_collisions_separately(
    db_context,
    monkeypatch,
    custom,
    cid,
    trigger,
    name,
    old_prefixes,
    new_prefixes,
    enabled,
    parent_enabled,
    rejected,
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.config.command_aliases import (
        COMMAND_DEFAULTS,
        normalize_command_aliases,
        serialize_command_aliases,
    )
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    raw_aliases = {command_id: {"enabled": False} for command_id in COMMAND_DEFAULTS}
    raw_aliases[cid] = {"triggers": [trigger], "enabled": enabled}
    aliases = normalize_command_aliases(raw_aliases)
    await service.set_settings(
        {
            "command_extra_prefixes": json.dumps(old_prefixes),
            "command_aliases": json.dumps(serialize_command_aliases(aliases)),
        }
    )
    async with factory() as session, session.begin():
        binding = RustRconBinding(
            alias="rcon1" if custom else name,
            host="localhost",
            enabled=parent_enabled,
        )
        session.add(binding)
        await session.flush()
        if custom:
            session.add(
                RustRconCustomCommand(
                    name=name, template="status", binding_id=binding.id
                )
            )
    await service.load()
    body = SettingsUpdateRequest(command_extra_prefixes=new_prefixes)
    if rejected:
        with pytest.raises(HTTPException, match="冲突") as exc:
            await settings_api.update_settings(body, None)
        assert exc.value.status_code == 400
    else:
        saved = await settings_api.update_settings(body, None)
        assert saved.command_extra_prefixes == new_prefixes
    expected = old_prefixes if rejected else new_prefixes
    async with factory() as session:
        assert (
            json.loads(
                (await session.get(SystemSetting, "command_extra_prefixes")).value
            )
            == expected
        )
    assert service.get_snapshot().command_extra_prefixes == expected


@pytest.mark.asyncio
async def test_prefix_patch_compares_group_custom_extract_grammar(
    db_context, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    await service.set_settings({"command_extra_prefixes": "[]"})
    async with factory() as session, session.begin():
        binding = RustRconBinding(alias="rcon1", host="localhost")
        session.add(binding)
        await session.flush()
        session.add(
            RustRconCustomCommand(
                name="!提取1234567890", template="status", binding_id=binding.id
            )
        )
    await service.load()
    with pytest.raises(HTTPException, match="冲突") as exc:
        await settings_api.update_settings(
            SettingsUpdateRequest(command_extra_prefixes=["!"]), None
        )
    assert exc.value.status_code == 400
    assert service.get_snapshot().command_extra_prefixes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True], ids=["binding", "custom"])
@pytest.mark.parametrize(
    "cid,old_trigger,old_enabled,patch,name,old_prefixes,new_prefixes,parent_enabled,rejected",
    [
        (
            "live_status",
            "live",
            True,
            {"triggers": ["server"]},
            "server",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "live_status",
            "live",
            True,
            {"triggers": ["!server"]},
            "server",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "live_status",
            "!server",
            False,
            {"enabled": True},
            "server",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "live_status",
            "live",
            True,
            {"triggers": ["!server"]},
            "server",
            [],
            ["!"],
            True,
            True,
        ),
        (
            "status",
            "status",
            True,
            {"triggers": ["!server"]},
            "server",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "dynamic_extract",
            "提取",
            True,
            {"triggers": ["server"]},
            "!server1234567890",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "group_special_title",
            "头衔",
            True,
            {"triggers": ["server"]},
            "server",
            ["!"],
            None,
            True,
            True,
        ),
        (
            "live_status",
            "server",
            True,
            {"triggers": ["server"]},
            "server",
            ["!"],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "server",
            True,
            {"enabled": True},
            "server",
            ["!"],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "server",
            True,
            {"triggers": ["safe"]},
            "server",
            ["!"],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "server",
            True,
            {"enabled": False},
            "server",
            ["!"],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "server",
            True,
            {"triggers": ["!server"]},
            "server",
            ["!"],
            [],
            True,
            False,
        ),
        (
            "live_status",
            "live",
            True,
            {"triggers": ["!server"]},
            "server",
            [],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "live",
            True,
            {"triggers": ["!server"]},
            "server",
            ["!", "!ser"],
            None,
            True,
            False,
        ),
        (
            "rust_player_bind",
            "bind",
            True,
            {"triggers": ["!server"]},
            ".server",
            ["!", "."],
            None,
            True,
            False,
        ),
        (
            "live_status",
            "live",
            True,
            {"triggers": ["!server"]},
            "server",
            ["!"],
            None,
            False,
            False,
        ),
    ],
)
async def test_alias_patch_compares_actual_old_and_new_rcon_grammars(
    db_context,
    monkeypatch,
    custom,
    cid,
    old_trigger,
    old_enabled,
    patch,
    name,
    old_prefixes,
    new_prefixes,
    parent_enabled,
    rejected,
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest
    from shared.config.command_aliases import (
        COMMAND_DEFAULTS,
        normalize_command_aliases,
        serialize_command_aliases,
    )
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_, SystemSetting = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    aliases = normalize_command_aliases(
        {
            command_id: {
                "enabled": command_id == cid and old_enabled,
                "triggers": [old_trigger] if command_id == cid else [],
            }
            for command_id in COMMAND_DEFAULTS
        }
    )
    original_settings = {
        "command_aliases": json.dumps(serialize_command_aliases(aliases)),
        "command_extra_prefixes": json.dumps(old_prefixes),
    }
    await service.set_settings(original_settings)
    async with factory() as session, session.begin():
        binding = RustRconBinding(
            alias="rcon1" if custom else name, host="localhost", enabled=parent_enabled
        )
        session.add(binding)
        await session.flush()
        if custom:
            session.add(
                RustRconCustomCommand(
                    name=name, template="status", binding_id=binding.id
                )
            )
    await service.load()
    body = SettingsUpdateRequest(
        command_aliases={cid: patch}, command_extra_prefixes=new_prefixes
    )
    if rejected:
        with pytest.raises(HTTPException, match="冲突") as exc:
            await settings_api.update_settings(body, None)
        assert exc.value.status_code == 400
    else:
        saved = await settings_api.update_settings(body, None)
        assert saved.command_aliases[cid].triggers == patch.get(
            "triggers", [old_trigger]
        )
        assert saved.command_aliases[cid].enabled == patch.get("enabled", old_enabled)
        assert saved.command_extra_prefixes == (
            old_prefixes if new_prefixes is None else new_prefixes
        )
    async with factory() as session:
        persisted = {
            key: (await session.get(SystemSetting, key)).value
            for key in original_settings
        }
    if rejected:
        assert persisted == original_settings
        assert serialize_command_aliases(
            service.get_snapshot().command_aliases
        ) == serialize_command_aliases(aliases)
        assert service.get_snapshot().command_extra_prefixes == old_prefixes


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True], ids=["binding", "custom"])
@pytest.mark.parametrize(
    "operation",
    [
        "create",
        "rename",
        "enable",
        "raw_create",
        "disable_rename",
        "safe_rename",
        "noop",
        "metadata",
        "create_disabled",
        "longest_create",
        "delete",
    ],
)
async def test_rcon_crud_rejects_only_new_builtin_grammar_collisions(
    db_context, monkeypatch, custom, operation
):
    import json
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from sqlalchemy import select

    from admin.api.v1 import rust_rcon as binding_api
    from admin.api.v1 import rust_rcon_custom as custom_api
    from admin.schemas.rust_rcon import RustRconBindingCreate, RustRconBindingUpdate
    from admin.schemas.rust_rcon_custom import (
        RustRconCustomCommandCreateRequest,
        RustRconCustomCommandUpdateRequest,
    )
    from shared.config.command_aliases import (
        COMMAND_DEFAULTS,
        normalize_command_aliases,
        serialize_command_aliases,
    )
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    for module in (binding_api, custom_api):
        monkeypatch.setattr(module, "get_session", lambda: factory())
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    monkeypatch.setattr(binding_api, "encrypt_value", lambda value: "")
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    aliases = normalize_command_aliases(
        {
            cid: {
                "enabled": cid == "live_status",
                "triggers": ["server" if operation == "raw_create" else "!server"],
            }
            for cid in COMMAND_DEFAULTS
        }
    )
    await service.set_settings(
        {
            "command_aliases": json.dumps(serialize_command_aliases(aliases)),
            "command_extra_prefixes": json.dumps(
                ["!", "!ser"] if operation == "longest_create" else ["!"]
            ),
        }
    )
    model = RustRconCustomCommand if custom else RustRconBinding
    creating = operation in (
        "create",
        "raw_create",
        "create_disabled",
        "longest_create",
    )
    row_id = None
    async with factory() as session, session.begin():
        parent = RustRconBinding(alias="rcon1", host="localhost") if custom else None
        if parent:
            session.add(parent)
            await session.flush()
        if not creating:
            name = "safe" if operation in ("rename", "disable_rename") else "server"
            row = (
                RustRconCustomCommand(
                    name=name,
                    template="status",
                    binding_id=parent.id,
                    enabled=operation != "enable",
                )
                if custom
                else RustRconBinding(
                    alias=name, host="localhost", enabled=operation != "enable"
                )
            )
            session.add(row)
            await session.flush()
            row_id = row.id
        parent_id = parent.id if parent else None
    await service.load()
    reload = AsyncMock(wraps=service.reload)
    monkeypatch.setattr(service, "reload", reload)

    async def rows():
        async with factory() as session:
            return [
                (row.id, row.name if custom else row.alias, row.enabled)
                for row in (
                    await session.scalars(select(model).order_by(model.id))
                ).all()
            ]

    before = await rows()
    if creating:
        if custom:
            request = RustRconCustomCommandCreateRequest(
                name="server",
                template="status",
                binding_id=parent_id,
                allowed_qq_ids=["123"],
                enabled=operation != "create_disabled",
            )
            action = custom_api.create_rust_rcon_custom_command(request, None)
        else:
            request = RustRconBindingCreate(
                alias="server",
                host="localhost",
                password="test-only",
                allowed_qq_ids=["123"],
                enabled=operation != "create_disabled",
            )
            action = binding_api.create_rust_rcon_binding(request, None)
    elif operation == "delete":
        action = (
            custom_api.delete_rust_rcon_custom_command(row_id, None)
            if custom
            else binding_api.delete_rust_rcon_binding(row_id, None)
        )
    else:
        changes = {}
        if operation in ("rename", "disable_rename", "safe_rename", "noop"):
            changes["name" if custom else "alias"] = (
                "safe" if operation == "safe_rename" else "server"
            )
        if operation in ("enable", "disable_rename"):
            changes["enabled"] = operation == "enable"
        if operation == "metadata":
            changes["template" if custom else "host"] = (
                "status " if custom else "127.0.0.1"
            )
        action = (
            custom_api.update_rust_rcon_custom_command(
                row_id, RustRconCustomCommandUpdateRequest(**changes), None
            )
            if custom
            else binding_api.update_rust_rcon_binding(
                row_id, RustRconBindingUpdate(**changes), None
            )
        )
    if operation in ("create", "rename", "enable", "raw_create"):
        with pytest.raises(HTTPException, match="冲突") as exc:
            await action
        assert exc.value.status_code in (400, 409)
        assert await rows() == before
        reload.assert_not_awaited()
    else:
        await action
        reload.assert_awaited_once()
        if operation == "delete":
            assert await rows() == []


@pytest.mark.asyncio
async def test_rcon_crud_with_default_builtin_commands(db_context, monkeypatch):
    from fastapi import HTTPException

    from admin.api.v1 import rust_rcon as bindings
    from admin.api.v1 import rust_rcon_custom as custom
    from admin.schemas.rust_rcon import RustRconBindingCreate, RustRconBindingUpdate
    from admin.schemas.rust_rcon_custom import (
        RustRconCustomCommandCreateRequest,
        RustRconCustomCommandUpdateRequest,
    )
    from shared.config.command_aliases import default_config

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    for module in (bindings, custom):
        monkeypatch.setattr(module, "get_session", lambda: factory())
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    monkeypatch.setattr(bindings, "encrypt_value", lambda value: "")
    await service.load()
    assert service.get_snapshot().command_aliases == default_config()
    server = await bindings.create_rust_rcon_binding(
        RustRconBindingCreate(
            alias="rcon1",
            host="localhost",
            password="test-only",
            allowed_qq_ids=["123"],
        ),
        None,
    )
    command = await custom.create_rust_rcon_custom_command(
        RustRconCustomCommandCreateRequest(
            name="查服", template="status", binding_id=server.id, allowed_qq_ids=["123"]
        ),
        None,
    )
    assert server.enabled and command.enabled
    for change in (
        {"alias": "east"},
        {"enabled": False},
        {"enabled": True},
        {"host": "127.0.0.1"},
    ):
        server = await bindings.update_rust_rcon_binding(
            server.id, RustRconBindingUpdate(**change), None
        )
    assert server.enabled and server.alias == "east" and server.host == "127.0.0.1"
    for change in ({"name": "查在线"}, {"enabled": False}, {"enabled": True}):
        command = await custom.update_rust_rcon_custom_command(
            command.id, RustRconCustomCommandUpdateRequest(**change), None
        )
    assert command.enabled and command.name == "查在线"
    for alias in ("status", "AI吗"):
        with pytest.raises(HTTPException, match="冲突"):
            await bindings.update_rust_rcon_binding(
                server.id, RustRconBindingUpdate(alias=alias), None
            )
    for name in ("监控列表", "Ai吗？"):
        with pytest.raises(HTTPException, match="冲突"):
            await custom.update_rust_rcon_custom_command(
                command.id, RustRconCustomCommandUpdateRequest(name=name), None
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,rejected",
    [("enable", True), ("rename_enable", True), ("stable_rename", False)],
)
async def test_parent_binding_enable_checks_existing_custom_grammar(
    db_context, monkeypatch, operation, rejected
):
    import json

    from fastapi import HTTPException

    from admin.api.v1 import rust_rcon as binding_api
    from admin.schemas.rust_rcon import RustRconBindingUpdate
    from shared.config.command_aliases import (
        COMMAND_DEFAULTS,
        normalize_command_aliases,
        serialize_command_aliases,
    )
    from shared.db.models import RustRconBinding, RustRconCustomCommand

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(binding_api, "get_session", lambda: factory())
    monkeypatch.setattr(binding_api, "get_config_service", lambda: service)
    monkeypatch.setattr(
        "shared.config.command_aliases._configured_command_starts",
        lambda: frozenset({"/"}),
    )
    aliases = normalize_command_aliases(
        {
            cid: {"enabled": cid == "live_status", "triggers": ["!server"]}
            for cid in COMMAND_DEFAULTS
        }
    )
    await service.set_settings(
        {
            "command_aliases": json.dumps(serialize_command_aliases(aliases)),
            "command_extra_prefixes": '["!"]',
        }
    )
    async with factory() as session, session.begin():
        parent = RustRconBinding(
            alias="rcon1", host="localhost", enabled=operation == "stable_rename"
        )
        session.add(parent)
        await session.flush()
        parent_id = parent.id
        session.add(
            RustRconCustomCommand(
                name="server", template="status", binding_id=parent_id
            )
        )
    await service.load()
    changes = (
        {"enabled": True}
        if operation == "enable"
        else {"alias": "rcon2", "enabled": True}
    )
    if rejected:
        with pytest.raises(HTTPException, match="冲突"):
            await binding_api.update_rust_rcon_binding(
                parent_id, RustRconBindingUpdate(**changes), None
            )
        async with factory() as session:
            row = await session.get(RustRconBinding, parent_id)
            assert row.alias == "rcon1"
            assert not row.enabled
    else:
        saved = await binding_api.update_rust_rcon_binding(
            parent_id, RustRconBindingUpdate(**changes), None
        )
        assert saved.alias == "rcon2"
        assert saved.enabled


@pytest.mark.parametrize("color_source", ["image", "avatar"])
async def test_dynamic_image_mode_settings_round_trip(
    db_context, monkeypatch, color_source
):
    from admin.api.v1 import settings as settings_api
    from admin.schemas.settings import SettingsUpdateRequest

    _, factory, ConfigService, *_ = db_context
    service = ConfigService()
    monkeypatch.setattr("shared.config.service.get_session", lambda: factory())
    monkeypatch.setattr(settings_api, "get_config_service", lambda: service)
    assert service.get_snapshot().dynamic_card_color_source == "avatar"
    snapshot = await service.load()
    assert snapshot.dynamic_image_mode == "screenshot"
    assert snapshot.dynamic_card_color_source == "avatar"
    assert (await settings_api.get_settings(None)).dynamic_card_color_source == "avatar"
    result = await settings_api.update_settings(
        SettingsUpdateRequest(
            dynamic_image_mode="card", dynamic_card_color_source=color_source
        ),
        None,
    )
    assert result.dynamic_image_mode == "card"
    assert result.dynamic_card_color_source == color_source
    snapshot = await service.load()
    assert snapshot.dynamic_image_mode == "card"
    assert snapshot.dynamic_card_color_source == color_source
    assert service.get_snapshot().dynamic_enable_screenshot is True
