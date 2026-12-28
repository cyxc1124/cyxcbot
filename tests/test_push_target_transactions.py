"""Exercise the old metadata endpoints against a real transaction, stubbing only the external lookups and reload."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_push_queue import isolated_push_db as isolated_push_db

from shared.push.subscriptions import capture_subscriptions


@pytest.mark.parametrize("kind", ["dynamic", "live"])
async def test_create_target_transaction(isolated_push_db, monkeypatch, kind):
    from admin.api.v1 import targets as api
    from admin.schemas.targets import DynamicTargetCreate, LiveTargetCreate

    session, _ = isolated_push_db
    config = SimpleNamespace(reload=AsyncMock())
    resolver = AsyncMock(return_value="测试")
    monkeypatch.setattr(api, "get_session", session)
    monkeypatch.setattr(api, "get_config_service", lambda: config)
    monkeypatch.setattr(api, f"resolve_{kind}_target_name", resolver)
    key, value, constructor = (
        ("uid", "123", DynamicTargetCreate)
        if kind == "dynamic"
        else ("room_id", "888", LiveTargetCreate)
    )
    body = constructor(**{key: f" {value} "}, group_ids=[" 1 "], user_ids=[])
    result = await getattr(api, f"create_{kind}_target")(body, MagicMock())
    resolver.assert_awaited_once_with(value, None)
    config.reload.assert_awaited_once()
    assert getattr(result, key) == value and result.group_ids == ["1"]
    async with session() as db:
        scope = await capture_subscriptions(
            f"{kind}_monitor", value, ["1"], [], session=db
        )
        assert scope["group:1"]
