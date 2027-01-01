"""Verify command diagnostics against the OneBot SDK's unwrapped API result."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.utils import handle_api_result
from nonebot.log import logger
from test_plugin_message_logging import _plugin
from test_video_query_reply_budget import _official_event, _video
from test_video_query_reply_budget import pipeline as pipeline

from shared.config.command_aliases import default_config


@pytest.mark.parametrize(
    "command", ["最新动态", "置顶动态", "最新视频", "提取", "私聊提取"]
)
@pytest.mark.parametrize("outcome", ["accepted", "async", "zero", "opaque"])
async def test_command_waits_for_a_usable_receipt(
    command, outcome, pipeline, monkeypatch
):
    video, _, _, set_results = pipeline
    response = {
        "accepted": {"status": "ok", "retcode": 0, "data": {"message_id": -2}},
        "async": {"status": "async", "retcode": 1, "data": None},
        "zero": {"status": "ok", "retcode": 0, "data": {"message_id": "0"}},
        "opaque": {
            "status": "ok",
            "retcode": 0,
            "data": {"message_id": "private-marker", "ok": True},
        },
    }[outcome]
    post = AsyncMock(return_value=handle_api_result(response))
    bot = SimpleNamespace(self_id="999", send_group_msg=post, send_private_msg=post)
    event = SimpleNamespace(
        group_id=None if command == "私聊提取" else 1001,
        user_id=2001,
        get_plaintext=lambda: "/" + command,
        is_tome=lambda: True,
    )
    dynamic = _plugin("dynamic_monitor", monkeypatch)
    monkeypatch.setattr(dynamic, "logger", logger)
    monkeypatch.setattr(
        dynamic, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    monkeypatch.setattr(
        dynamic.Config,
        "from_service",
        lambda: SimpleNamespace(get_uids_by_group_id=lambda _: ["42"]),
    )
    fetch = AsyncMock(return_value=Message("private-marker"))
    monkeypatch.setattr(
        dynamic.dynamic_monitor,
        "dynamic_monitor_instance",
        SimpleNamespace(get_latest_dynamic=fetch, get_pinned_dynamic=fetch),
    )
    set_results({"42": [_video(42, cover=False)]}, "1001")
    lines = []
    sink = logger.add(lines.append, level="INFO", diagnose=False)
    try:
        if command == "最新视频":
            await video.handle_video_commands(bot, event)
        elif command.endswith("提取"):
            confirmed = await dynamic.dynamic_extract._send_reply(
                bot, event, Message("private-marker")
            )
            assert confirmed == (outcome == "accepted")
        else:
            await dynamic.handle_dynamic_commands(bot, event)
    finally:
        logger.remove(sink)
    post.assert_awaited_once()
    assert "private-marker" not in "".join(lines)
    if outcome == "accepted":
        assert not [line for line in lines if line.record["level"].no >= 30]
        if not command.endswith("提取"):
            assert "已回复" in "".join(lines)
    else:
        assert "已回复" not in "".join(lines)
        warnings = [line for line in lines if line.record["level"].no >= 30]
        assert len(warnings) == 1 and "未确认" in warnings[0]


async def test_confirmed_official_extract_remains_successful(pipeline, monkeypatch):
    _, bot, post, _ = pipeline
    extract = _plugin("dynamic_monitor", monkeypatch).dynamic_extract
    assert await extract._send_reply(bot, _official_event(), "text")
    post.assert_awaited_once()
