"""Tests for admin target name resolution (issue #89)."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import nonebot
import pytest

from tests.db_test_helpers import get_session_provider, mock_async_session

os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(
        sqlalchemy_database_url=os.environ["SQLALCHEMY_DATABASE_URL"],
        alembic_startup_check=False,
    )
    nonebot.load_plugin("nonebot_plugin_orm")

from admin.services import target_metadata as tm


@pytest.mark.asyncio
async def test_resolve_dynamic_target_name_skips_bilibili_when_manual():
    with patch.object(tm, "resolve_up_name", new_callable=AsyncMock) as mock_resolve:
        result = await tm.resolve_dynamic_target_name("12345", "手动名称")
    assert result == "手动名称"
    mock_resolve.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_live_target_name_skips_bilibili_when_manual():
    with patch.object(
        tm, "resolve_live_streamer_name", new_callable=AsyncMock
    ) as mock_resolve:
        result = await tm.resolve_live_target_name("123", "主播名")
    assert result == "主播名"
    mock_resolve.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dynamic_target_name_fetches_when_no_manual():
    with patch.object(
        tm, "resolve_up_name", new_callable=AsyncMock, return_value="B站昵称"
    ) as mock_resolve:
        result = await tm.resolve_dynamic_target_name("12345", None)
    assert result == "B站昵称"
    mock_resolve.assert_awaited_once_with("12345")


@pytest.mark.asyncio
async def test_resolve_up_name_reuses_passed_session():
    session = MagicMock()
    with patch.object(
        tm, "_resolve_up_name_with_session", new_callable=AsyncMock, return_value="昵称"
    ) as mock_inner:
        result = await tm.resolve_up_name("99", session=session)
    assert result == "昵称"
    mock_inner.assert_awaited_once_with(session, "99")


@pytest.mark.asyncio
async def test_nickname_lookup_wrappers_only_report_safe_failure_details(monkeypatch):
    marker = "private-nickname-failure"
    monkeypatch.setattr(
        tm, "_resolve_up_name_with_session", AsyncMock(side_effect=ValueError(marker))
    )
    monkeypatch.setattr(
        tm.aiohttp, "ClientSession", MagicMock(return_value=AsyncMock())
    )
    lines = []
    sink = tm.logger.add(lines.append, level="WARNING", diagnose=False)
    try:
        assert await tm.resolve_up_name("99", session=MagicMock()) is None
        assert await tm.resolve_up_name(marker, session=MagicMock()) is None
        await tm.resolve_missing_dynamic_target_names([(1, "99")])
    finally:
        tm.logger.remove(sink)
    assert len(lines) == 3
    assert "99" in lines[0].record["message"]
    assert all("ValueError" in line and not line.record["exception"] for line in lines)
    assert marker not in "".join(lines)


@pytest.mark.asyncio
async def test_batch_resolve_missing_dynamic_names_uses_single_session():
    calls: list[str] = []

    async def fake_resolve(session, uid: str) -> str | None:
        calls.append(uid)
        assert session is shared_session
        return f"name-{uid}"

    shared_session = MagicMock()
    mock_db_session = mock_async_session()

    target_a = MagicMock()
    target_a.name = None
    target_a.uid = "111"
    target_b = MagicMock()
    target_b.name = None
    target_b.uid = "222"

    async def fake_get(_model, target_id: int):
        return {1: target_a, 2: target_b}.get(target_id)

    mock_db_session.get = AsyncMock(side_effect=fake_get)

    with (
        patch.object(
            tm.aiohttp,
            "ClientSession",
            return_value=AsyncMock(
                __aenter__=AsyncMock(return_value=shared_session),
                __aexit__=AsyncMock(return_value=None),
            ),
        ),
        patch.object(tm, "_resolve_up_name_with_session", side_effect=fake_resolve),
        patch(
            "nonebot_plugin_orm.get_session",
            new=get_session_provider(mock_db_session),
        ),
    ):
        await tm.resolve_missing_dynamic_target_names([(1, "111"), (2, "222")])

    assert calls == ["111", "222"]
    assert target_a.name == "name-111"
    assert target_b.name == "name-222"


@pytest.mark.asyncio
async def test_batch_resolve_skips_stale_dynamic_uid():
    shared_session = MagicMock()
    mock_db_session = mock_async_session()

    target = MagicMock()
    target.name = None
    target.uid = "999"
    mock_db_session.get = AsyncMock(return_value=target)

    with (
        patch.object(
            tm.aiohttp,
            "ClientSession",
            return_value=AsyncMock(
                __aenter__=AsyncMock(return_value=shared_session),
                __aexit__=AsyncMock(return_value=None),
            ),
        ),
        patch.object(
            tm,
            "_resolve_up_name_with_session",
            new_callable=AsyncMock,
            return_value="old-name",
        ),
        patch(
            "nonebot_plugin_orm.get_session",
            new=get_session_provider(mock_db_session),
        ),
    ):
        await tm.resolve_missing_dynamic_target_names([(1, "111")])

    assert target.name is None


@pytest.mark.asyncio
async def test_batch_resolve_skips_stale_live_room_id():
    shared_session = MagicMock()
    mock_db_session = mock_async_session()

    target = MagicMock()
    target.name = None
    target.room_id = "888"
    mock_db_session.get = AsyncMock(return_value=target)

    with (
        patch.object(
            tm.aiohttp,
            "ClientSession",
            return_value=AsyncMock(
                __aenter__=AsyncMock(return_value=shared_session),
                __aexit__=AsyncMock(return_value=None),
            ),
        ),
        patch.object(
            tm,
            "_resolve_live_streamer_name_with_session",
            new_callable=AsyncMock,
            return_value="old-name",
        ),
        patch(
            "nonebot_plugin_orm.get_session",
            new=get_session_provider(mock_db_session),
        ),
    ):
        await tm.resolve_missing_live_target_names([(1, "111")])

    assert target.name is None


@pytest.mark.asyncio
async def test_list_endpoint_does_not_block_on_slow_bilibili(monkeypatch):
    """List handler returns before background name refresh completes."""
    import admin.api.v1.targets as targets_api

    slow_started = asyncio.Event()
    slow_release = asyncio.Event()

    async def slow_refresh(_items: list[tuple[int, str]]) -> None:
        slow_started.set()
        await slow_release.wait()

    target = MagicMock()
    target.id = 1
    target.uid = "123"
    target.name = None
    target.groups = []
    target.users = []
    target.enabled = True
    target.at_all = False
    target.created_at = target.updated_at = MagicMock()

    mock_session = mock_async_session()
    mock_session.scalars = AsyncMock(
        return_value=MagicMock(all=MagicMock(return_value=[target]))
    )

    spawned: list[asyncio.Task] = []

    def capture_spawn(name, coro, **kwargs):
        task = asyncio.create_task(coro)
        spawned.append(task)
        return task

    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(
        targets_api, "resolve_missing_dynamic_target_names", slow_refresh
    )
    monkeypatch.setattr(targets_api, "spawn_background_task", capture_spawn)

    result = await asyncio.wait_for(targets_api.list_dynamic_targets(MagicMock()), 0.1)

    assert len(result) == 1
    assert result[0].name is None
    await asyncio.sleep(0)
    assert slow_started.is_set()
    slow_release.set()
    if spawned:
        await asyncio.gather(*spawned, return_exceptions=True)


@pytest.mark.asyncio
async def test_create_dynamic_target_rejects_duplicate_before_bilibili(monkeypatch):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import DynamicTargetCreate

    body = DynamicTargetCreate(uid="123", group_ids=["1"], user_ids=[])

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(return_value=MagicMock())

    resolve_mock = AsyncMock(return_value="昵称")
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_dynamic_target_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.create_dynamic_target(body, MagicMock())

    assert exc_info.value.status_code == 409
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_create_dynamic_target_rejects_missing_recipients_before_bilibili(
    monkeypatch,
):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import DynamicTargetCreate

    body = DynamicTargetCreate(uid="123", group_ids=[], user_ids=[])

    resolve_mock = AsyncMock(return_value="昵称")
    monkeypatch.setattr(targets_api, "resolve_dynamic_target_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.create_dynamic_target(body, MagicMock())

    assert exc_info.value.status_code == 400
    assert "群组或好友" in str(exc_info.value.detail)
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_create_dynamic_target_rejects_whitespace_recipients_before_bilibili(
    monkeypatch,
):
    """空白-only 收件人归一化后应为空，须在名称解析前 400（issue #153）。"""
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import DynamicTargetCreate

    body = DynamicTargetCreate(uid="123", group_ids=[" "], user_ids=["  "])

    resolve_mock = AsyncMock(return_value="昵称")
    monkeypatch.setattr(targets_api, "resolve_dynamic_target_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.create_dynamic_target(body, MagicMock())

    assert exc_info.value.status_code == 400
    assert "群组或好友" in str(exc_info.value.detail)
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_create_dynamic_target_strips_uid_and_recipients(monkeypatch):
    """create 须用 strip 后的 uid/group_ids 查重、解析与入库（issue #153）。"""
    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import DynamicTargetCreate

    body = DynamicTargetCreate(uid=" 123 ", group_ids=[" 1 "], user_ids=[])
    synced: dict = {}

    async def capture_groups(_session, target, group_ids):
        synced["groups"] = list(group_ids)
        target.groups = [MagicMock(group_id=gid) for gid in group_ids]

    async def capture_users(_session, target, user_ids):
        synced["users"] = list(user_ids)
        target.users = [MagicMock(user_id=uid) for uid in user_ids]

    from datetime import datetime, timezone

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(return_value=None)
    mock_session.flush = AsyncMock()
    added: list = []
    mock_session.add = MagicMock(side_effect=lambda obj: added.append(obj))

    async def fake_refresh(obj, _attrs=None):
        obj.id = 1
        obj.created_at = obj.updated_at = datetime.now(timezone.utc)

    mock_session.refresh = AsyncMock(side_effect=fake_refresh)

    resolve_mock = AsyncMock(return_value="昵称")
    cfg = MagicMock()
    cfg.reload = AsyncMock()
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_dynamic_target_name", resolve_mock)
    monkeypatch.setattr(targets_api, "_sync_groups_dynamic", capture_groups)
    monkeypatch.setattr(targets_api, "_sync_users_dynamic", capture_users)
    monkeypatch.setattr(targets_api, "get_config_service", lambda: cfg)

    update_members = AsyncMock()
    monkeypatch.setattr(targets_api, "update_subscriptions", update_members)
    result = await targets_api.create_dynamic_target(body, MagicMock())
    update_members.assert_awaited_once_with(
        mock_session, "dynamic_monitor", "123", {("group", "1")}, fresh=True
    )

    assert added[0].uid == "123"
    assert synced["groups"] == ["1"]
    assert synced["users"] == []
    assert result.uid == "123"
    assert result.group_ids == ["1"]
    resolve_mock.assert_awaited_once_with("123", None)


@pytest.mark.asyncio
async def test_create_live_target_rejects_whitespace_recipients_before_bilibili(
    monkeypatch,
):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import LiveTargetCreate

    body = LiveTargetCreate(room_id="123", group_ids=[" "], user_ids=[])

    resolve_mock = AsyncMock(return_value="主播")
    monkeypatch.setattr(targets_api, "resolve_live_target_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.create_live_target(body, MagicMock())

    assert exc_info.value.status_code == 400
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_create_live_target_strips_room_id_and_recipients(monkeypatch):
    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import LiveTargetCreate

    body = LiveTargetCreate(room_id=" 888 ", group_ids=[" 1 "], user_ids=[])
    synced: dict = {}

    async def capture_groups(_session, target, group_ids):
        synced["groups"] = list(group_ids)
        target.groups = [MagicMock(group_id=gid) for gid in group_ids]

    async def capture_users(_session, target, user_ids):
        synced["users"] = list(user_ids)
        target.users = [MagicMock(user_id=uid) for uid in user_ids]

    from datetime import datetime, timezone

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(return_value=None)
    mock_session.flush = AsyncMock()
    added: list = []
    mock_session.add = MagicMock(side_effect=lambda obj: added.append(obj))

    async def fake_refresh(obj, _attrs=None):
        obj.id = 1
        obj.created_at = obj.updated_at = datetime.now(timezone.utc)

    mock_session.refresh = AsyncMock(side_effect=fake_refresh)

    resolve_mock = AsyncMock(return_value="主播")
    cfg = MagicMock()
    cfg.reload = AsyncMock()
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_live_target_name", resolve_mock)
    monkeypatch.setattr(targets_api, "_sync_groups_live", capture_groups)
    monkeypatch.setattr(targets_api, "_sync_users_live", capture_users)
    monkeypatch.setattr(targets_api, "get_config_service", lambda: cfg)

    update_members = AsyncMock()
    monkeypatch.setattr(targets_api, "update_subscriptions", update_members)
    result = await targets_api.create_live_target(body, MagicMock())
    update_members.assert_awaited_once_with(
        mock_session, "live_monitor", "888", {("group", "1")}, fresh=True
    )

    assert added[0].room_id == "888"
    assert synced["groups"] == ["1"]
    assert result.room_id == "888"
    resolve_mock.assert_awaited_once_with("888", None)


@pytest.mark.asyncio
async def test_create_live_target_rejects_duplicate_before_bilibili(monkeypatch):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import LiveTargetCreate

    body = LiveTargetCreate(room_id="123", group_ids=["1"], user_ids=[])

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(return_value=MagicMock())

    resolve_mock = AsyncMock(return_value="主播")
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_live_target_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.create_live_target(body, MagicMock())

    assert exc_info.value.status_code == 409
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_list_dynamic_targets_builds_missing_before_commit(monkeypatch):
    """Missing-name queue must use scalar reads inside the transaction."""
    import admin.api.v1.targets as targets_api

    class ExpiringNameTarget:
        id = 1
        uid = "789"
        groups: list = []
        users: list = []
        enabled = True
        at_all = False
        created_at = updated_at = MagicMock()

        def __init__(self) -> None:
            self._reads = 0

        @property
        def name(self) -> None:
            self._reads += 1
            if self._reads > 2:
                raise RuntimeError("lazy refresh after commit")
            return None

    target = ExpiringNameTarget()
    mock_session = mock_async_session()
    mock_session.scalars = AsyncMock(
        return_value=MagicMock(all=MagicMock(return_value=[target]))
    )

    captured: list[tuple[int, str]] = []

    async def capture_resolve(items: list[tuple[int, str]]) -> None:
        captured.extend(items)

    tasks: list[asyncio.Task] = []
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(
        targets_api, "resolve_missing_dynamic_target_names", capture_resolve
    )
    monkeypatch.setattr(
        targets_api,
        "spawn_background_task",
        lambda _name, coro: tasks.append(asyncio.create_task(coro)),
    )

    result = await targets_api.list_dynamic_targets(MagicMock())
    if tasks:
        await asyncio.gather(*tasks)

    assert len(result) == 1
    assert captured == [(1, "789")]


@pytest.mark.asyncio
async def test_update_dynamic_target_rejects_duplicate_uid_before_bilibili(
    monkeypatch,
):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import DynamicTargetUpdate

    body = DynamicTargetUpdate(uid="999", name="")

    target = MagicMock()
    target.uid = "111"
    target.name = None
    target.groups = [MagicMock(group_id="1")]
    target.users = []

    conflict = MagicMock()

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(side_effect=[target, conflict])

    resolve_mock = AsyncMock(return_value="昵称")
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_up_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.update_dynamic_target(1, body, MagicMock())

    assert exc_info.value.status_code == 409
    resolve_mock.assert_not_called()


@pytest.mark.asyncio
async def test_update_live_target_rejects_duplicate_room_before_bilibili(monkeypatch):
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api
    from admin.schemas.targets import LiveTargetUpdate

    body = LiveTargetUpdate(room_id="999", name="")

    target = MagicMock()
    target.room_id = "111"
    target.name = None
    target.groups = [MagicMock(group_id="1")]
    target.users = []

    conflict = MagicMock()

    mock_session = mock_async_session()
    mock_session.scalar = AsyncMock(side_effect=[target, conflict])

    resolve_mock = AsyncMock(return_value="主播")
    monkeypatch.setattr(targets_api, "get_session", get_session_provider(mock_session))
    monkeypatch.setattr(targets_api, "resolve_live_streamer_name", resolve_mock)

    with pytest.raises(HTTPException) as exc_info:
        await targets_api.update_live_target(1, body, MagicMock())

    assert exc_info.value.status_code == 409
    resolve_mock.assert_not_called()


def test_normalize_x_username_strips_space_before_at():
    import admin.api.v1.targets as targets_api

    assert targets_api._normalize_x_username(" @Example") == "example"
    assert targets_api._normalize_x_username("@Example") == "example"
    assert targets_api._normalize_x_username("  FoO  ") == "foo"


def test_parse_x_username_rejects_invalid_handles():
    from fastapi import HTTPException

    import admin.api.v1.targets as targets_api

    assert targets_api._parse_x_username(" @Example") == "example"
    with pytest.raises(HTTPException) as exc_info:
        targets_api._parse_x_username("user/name")
    assert exc_info.value.status_code == 400
    with pytest.raises(HTTPException):
        targets_api._parse_x_username("user name")
    with pytest.raises(HTTPException):
        targets_api._parse_x_username("a" * 16)


@pytest.mark.asyncio
async def test_resolve_missing_x_names_backs_off_after_failure(monkeypatch):
    monkeypatch.setattr(tm, "_x_proxy_and_bearer", lambda: (None, "test"))
    tm._x_profile_attempts.clear()
    alice, bob, carol = (MagicMock(username=name) for name in ("alice", "bob", "carol"))
    lookup = AsyncMock(return_value=None)
    with patch.object(tm, "resolve_x_user", lookup):
        await tm.resolve_missing_x_target_names([alice, bob])
        # 失败后列表再次打开：冷却期内不再请求 X API。
        await tm.resolve_missing_x_target_names([alice])
        await tm.resolve_missing_x_target_names([carol, alice])
    assert [c.args[0] for c in lookup.await_args_list] == ["alice", "bob", "carol"]

    # 冷却期过后允许重试。
    for key in tm._x_profile_attempts:
        tm._x_profile_attempts[key] -= tm._X_PROFILE_RETRY_SECONDS
    with patch.object(tm, "resolve_x_user", lookup):
        await tm.resolve_missing_x_target_names([alice])
    assert lookup.await_count == 4
    tm._x_profile_attempts.clear()
