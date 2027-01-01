"""A stale whole-list PUT must not restore permissions revoked in another tab."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_config_service_load_perf import _ensure_real_db_modules
from test_config_service_load_perf import db_context as db_context

from admin.schemas.groups import GroupMessagePolicyUpdateRequest
from admin.schemas.private import PrivateMessagePolicyUpdateRequest
from shared.config.types import MessagePolicyConflict


@pytest.mark.parametrize("scope", ["group", "private"])
async def test_stale_filtered_enable_keeps_revocations(db_context, monkeypatch, scope):
    from admin.api.v1 import groups, private

    _, factory, ConfigService, *_ = db_context
    monkeypatch.setattr("shared.config.service.get_session", factory)
    first, stale = ConfigService(), ConfigService()
    if scope == "group":
        api, kind, body = groups, "group", GroupMessagePolicyUpdateRequest
        roster = "get_group_list_with_status"
    else:
        api, kind, body = private, "user", PrivateMessagePolicyUpdateRequest
        roster = "get_friend_list_with_availability"
    items = [{f"{kind}_id": value} for value in ("1001", "1002", "1003")]
    monkeypatch.setattr(api, roster, AsyncMock(return_value=(items, "ok")))
    field = f"enabled_{kind}_ids"
    # Existing installations can have an allowlist with no revision row.
    await first.set_settings({f"message_{field}": '["1001", "1003"]'})
    await first.load()
    await stale.load()
    monkeypatch.setattr(api, "get_config_service", lambda: first)
    before = await api.get_message_policy(None)
    assert before.revision == 0
    assert getattr(before, field) == ["1001", "1003"]
    saved = await api.update_message_policy(
        body(restrict=True, **{field: ["1003"]}), None
    )
    assert saved.revision == 1

    # The other worker still holds its original snapshot. Check the DB version.
    monkeypatch.setattr(api, "get_config_service", lambda: stale)
    assert (await api.get_message_policy(None)).revision == 0
    for kwargs in ({"revision": before.revision}, {}):
        with pytest.raises(HTTPException, match="权限已变更") as error:
            await api.update_message_policy(
                body(restrict=True, **{field: ["1001", "1003", "1002"]}, **kwargs), None
            )
        assert error.value.status_code == 409
        fresh = await api.get_message_policy(None)
        assert fresh.revision == 1
        assert getattr(fresh, field) == ["1003"]

    saved = await api.update_message_policy(
        body(restrict=True, revision=fresh.revision, **{field: ["1003", "1002"]}), None
    )
    assert saved.revision == 2
    assert getattr(saved, field) == ["1003", "1002"]
    assert saved.restrict
    assert (await first.load()).message_group_revision == (2 if scope == "group" else 0)
    assert first.get_snapshot().message_private_revision == (
        2 if scope == "private" else 0
    )


async def test_concurrent_first_message_writes_have_one_winner(tmp_path, monkeypatch):
    ConfigService, Model, *_ = _ensure_real_db_modules()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'policy.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Model.metadata.create_all)
        monkeypatch.setattr(
            "shared.config.service.get_session",
            async_sessionmaker(engine, expire_on_commit=False),
        )

        async def write(ids):
            await ConfigService().set_settings(
                {"message_enabled_group_ids": json.dumps(ids)},
                message_revision=("group", 0),
            )
            return ids

        async with asyncio.timeout(10):
            outcomes = await asyncio.gather(
                write(["1001"]), write(["1002"]), return_exceptions=True
            )
        assert (
            sum(isinstance(outcome, MessagePolicyConflict) for outcome in outcomes) == 1
        )
        (winner,) = (outcome for outcome in outcomes if isinstance(outcome, list))
        snapshot = await ConfigService().load()
        assert snapshot.message_group_revision == 1
        assert snapshot.message_enabled_group_ids == winner
    finally:
        await engine.dispose()
