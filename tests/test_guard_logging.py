"""The guard still ignores every blocked event, while actionable hints are bounded."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


def test_ignored_messages_and_first_official_hint(tmp_path):
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        check=True,
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        },
        timeout=30,
    )


def test_hint_cache_does_not_grow_with_unique_sessions(monkeypatch):
    from shared.logging import guard

    monkeypatch.setattr(guard, "_last_hint", guard._last_hint.copy())
    for n in range(guard._MAX_SESSIONS + 1):
        assert guard.should_log_guard_hint("group", str(n))
    assert len(guard._last_hint) == guard._MAX_SESSIONS
    assert guard.should_log_guard_hint("group", "0")
    assert not guard.should_log_guard_hint("group", str(guard._MAX_SESSIONS))


async def _check():
    import nonebot
    from nonebot.log import logger
    from nonebot.message import handle_event

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    nonebot.init(sqlalchemy_database_url=os.environ["SQLALCHEMY_DATABASE_URL"])
    nonebot.load_plugin("nonebot_plugin_orm")
    import plugins.group_guard as group
    import plugins.private_guard as private
    from shared.adapter import sessions
    from shared.config.types import AppConfigSnapshot
    from shared.logging import guard
    from shared.logging.broadcast import web_broadcast_filter
    from shared.logging.inbound import install_inbound_log_policy, is_ignored_event

    snapshot = AppConfigSnapshot(
        message_group_restrict=True, message_private_restrict=True
    )
    group.get_config_service = private.get_config_service = lambda: SimpleNamespace(
        get_snapshot=lambda: snapshot
    )
    sessions.remember_official_session = group.remember_official_session = (
        private.remember_official_session
    ) = AsyncMock()
    clock = 100
    guard.monotonic = lambda: clock
    install_inbound_log_policy()
    bot = SimpleNamespace(type="sample", self_id="11")
    records, web = [], []
    logger.add(records.append, level=0)
    logger.add(web.append, level="DEBUG", filter=web_broadcast_filter)

    async def send(**data):
        await handle_event(
            bot,
            SimpleNamespace(
                get_type=lambda: "message",
                get_event_name=lambda: "message.test",
                get_log_string=lambda: "[message]: sensitive-marker",
                **data,
            ),
        )

    for _ in range(3):
        await send(group_id=42, user_id=37)
        await send(user_id=37)
        await send(group_openid="sample")
        await send(author=SimpleNamespace(user_openid="sample"))
    assert sum(m.record["level"].name == "INFO" for m in web) == 2
    clock += 600
    await send(group_openid="sample")
    ignored = [m.record for m in records if is_ignored_event(m.record["message"])]
    assert len(ignored) == 13
    assert all(row["level"].name == "DEBUG" for row in ignored)
    assert not any(is_ignored_event(m.record["message"]) for m in web)
    assert sum(m.record["level"].name == "INFO" for m in web) == 3
    assert not any("sensitive-marker" in str(m) for m in records)
    logger.info("Event message.test is ignored")
    assert web[-1].record["level"].name == "INFO"
    assert web[-1].record["name"] == "__main__"


if __name__ == "__main__":
    asyncio.run(_check())
