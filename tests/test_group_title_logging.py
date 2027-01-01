"""Exercise the real group title parser and handler with synthetic OneBot replies."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError
from nonebot.log import logger
from test_group_special_title_handler import _ensure_nonebot

from shared.config.command_aliases import default_config
from shared.logging.broadcast import LogEntry


@pytest.fixture
def command(monkeypatch):
    _ensure_nonebot()
    from plugins.group_special_title import handler

    snap = SimpleNamespace(
        group_special_title_restrict=False,
        group_special_title_enabled_group_ids=[],
        group_special_title_daily_limit=1,
    )
    monkeypatch.setattr(
        handler,
        "get_config_service",
        lambda: SimpleNamespace(get_snapshot=lambda: snap),
    )
    monkeypatch.setattr(
        handler, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    monkeypatch.setattr(
        "shared.config.command_aliases.command_prefixes", lambda: frozenset({"/"})
    )
    monkeypatch.setattr(
        handler, "try_consume_daily_quota", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(handler, "release_daily_quota", AsyncMock())
    bot = SimpleNamespace(
        self_id="789",
        get_group_member_info=AsyncMock(return_value={"role": "owner"}),
        set_group_special_title=AsyncMock(),
    )
    lines = []
    sink = logger.add(lines.append, level="INFO", diagnose=False)

    async def run(title="私密标记"):
        event = SimpleNamespace(
            group_id=123, user_id=456, message=Message("/头衔 " + title)
        )
        await handler.handle_group_special_title(bot, event)
        for line in lines:
            assert line.record["exception"] is None
            for marker in (title, "private-marker"):
                assert marker not in str(line)
                assert marker not in LogEntry.from_loguru_record(line.record).message
        return lines

    try:
        yield bot, handler, run
    finally:
        logger.remove(sink)


async def test_invalid_bot_identity_is_one_safe_warning_before_role_lookup(command):
    bot, handler, run = command
    bot.self_id = "private-marker"
    (line,) = await run()
    assert line.record["level"].name == "WARNING"
    assert "身份无法确认" in line and "self=unknown" in line
    bot.get_group_member_info.assert_not_awaited()
    handler.try_consume_daily_quota.assert_not_awaited()
    bot.set_group_special_title.assert_not_awaited()


@pytest.mark.parametrize("valid", [True, False])
async def test_title_text_not_logged(command, valid):
    bot, handler, run = command
    title = "私密标记" if valid else "invalid-private-marker"
    lines = await run(title)
    assert len(lines) == 1 and f"length={len(title)}" in lines[0]
    assert lines[0].record["level"].name == "INFO"
    if valid:
        bot.set_group_special_title.assert_awaited_once_with(
            group_id=123, user_id=456, special_title=title
        )
    else:
        bot.get_group_member_info.assert_not_awaited()
        handler.try_consume_daily_quota.assert_not_awaited()


@pytest.mark.parametrize(
    "role",
    [
        None,
        {},
        {"role": "private-marker"},
        {"role": "member"},
        ActionFailed(retcode=100, data="private-marker"),
    ],
)
async def test_role_unknown_and_non_owner_are_distinct(command, role):
    bot, handler, run = command
    if isinstance(role, Exception):
        bot.get_group_member_info.side_effect = role
    else:
        bot.get_group_member_info.return_value = role
    lines = await run()
    assert len(lines) == 1 and lines[0].record["level"].name == "WARNING"
    assert ("非群主" in lines[0]) == (role == {"role": "member"})
    if isinstance(role, Exception):
        assert "retcode=100" in lines[0]
    handler.try_consume_daily_quota.assert_not_awaited()
    bot.set_group_special_title.assert_not_awaited()


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (ActionFailed(retcode=101, message="private-marker"), "retcode=101"),
        (ActionFailed(retcode="private-marker"), "retcode=unknown"),
        (NetworkError("private-marker"), "NetworkError"),
    ],
)
async def test_title_failure_logs_only_safe_code_and_releases_quota(
    command, exc, reason
):
    bot, handler, run = command
    bot.set_group_special_title.side_effect = exc
    lines = await run()
    assert len(lines) == 1 and reason in lines[0] and "length=4" in lines[0]
    assert lines[0].record["level"].name == "WARNING"
    handler.try_consume_daily_quota.assert_awaited_once()
    handler.release_daily_quota.assert_awaited_once()
