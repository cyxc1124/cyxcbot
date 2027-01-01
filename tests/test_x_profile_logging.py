"""X profile cooldown tracks attempted lookups only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from admin.services import target_metadata as metadata  # noqa: E402


@pytest.fixture
def profile_batch(monkeypatch):
    snapshot = SimpleNamespace(x_proxy=None, x_api_bearer="", x_api_bearer_set=True)
    monkeypatch.setattr(
        metadata,
        "get_config_service",
        lambda: SimpleNamespace(get_snapshot=lambda: snapshot),
    )
    monkeypatch.setattr(metadata, "_x_profile_attempts", {})
    monkeypatch.setattr(metadata, "create_session", MagicMock())
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(metadata.XApiClient, "get_user_by_username", lookup)
    items = [SimpleNamespace(username=f"user{i}") for i in range(100)]
    lines = []
    sink = logger.add(lambda msg: lines.append(msg.record["message"]), level="WARNING")
    try:
        yield snapshot, items, lookup, lines
    finally:
        logger.remove(sink)


async def test_missing_bearer_warns_once_without_claiming_cooldown(profile_batch):
    snapshot, items, lookup, lines = profile_batch
    await metadata.resolve_missing_x_target_names(items)
    assert len(lines) == 1 and "Bearer Token" in lines[0]
    metadata.create_session.assert_not_called()
    assert not metadata._x_profile_attempts

    snapshot.x_api_bearer = "test"
    await metadata.resolve_missing_x_target_names(items)
    await metadata.resolve_missing_x_target_names(items)
    assert lookup.await_count == len(items)
    assert len(metadata._x_profile_attempts) == len(items)


@pytest.mark.parametrize("cancel", [True, False])
async def test_mid_batch_stop_keeps_unattempted_profiles_available(
    profile_batch, cancel
):
    snapshot, items, lookup, lines = profile_batch
    snapshot.x_api_bearer = "test"

    async def stop(_):
        if cancel:
            raise asyncio.CancelledError
        snapshot.x_api_bearer = ""

    lookup.side_effect = stop
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await metadata.resolve_missing_x_target_names(items)
    else:
        await metadata.resolve_missing_x_target_names(items)
    assert len(lines) == int(not cancel)
    assert list(metadata._x_profile_attempts) == ["user0"]
    snapshot.x_api_bearer = "test"
    lookup.side_effect = None
    await metadata.resolve_missing_x_target_names(items)
    assert lookup.await_count == len(items)
