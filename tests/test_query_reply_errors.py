"""A failed reply must not be echoed, treated as a failed query, or resent."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed as OneBotError
from nonebot.adapters.qq import Adapter, Bot
from nonebot.adapters.qq.config import Config
from nonebot.adapters.qq.exception import ActionFailed, UnauthorizedException
from nonebot.drivers import Response
from nonebot.log import logger
from test_plugin_message_logging import _plugin
from test_video_query_reply_budget import (
    _official_event,
    _video,
)
from test_video_query_reply_budget import (
    pipeline as pipeline,
)

from shared.adapter.official_runtime import OfficialQQAdapter, _bot_info


@pytest.fixture
def errors():
    lines = []
    sink = logger.add(lines.append, level="WARNING", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert "private-marker" not in "".join(lines)


@pytest.fixture
def live(pipeline, monkeypatch):
    plugin = _plugin("live_monitor", monkeypatch)
    monkeypatch.setattr(plugin, "logger", logger)
    monkeypatch.setattr(plugin, "command_aliases_for_event", AsyncMock())
    monkeypatch.setattr(plugin, "match_command_arg", lambda *a, **kw: "42")
    lookup = AsyncMock(
        return_value={"room_id": "42", "streamer_name": "example", "is_living": False}
    )
    monkeypatch.setattr(
        plugin.live_monitor_mod,
        "live_monitor_instance",
        SimpleNamespace(check_room_now=lookup),
    )
    return plugin, lookup


@pytest.mark.parametrize("failure", ["401", "unknown", "gateway", "bad-expiry"])
async def test_live_final_reply_failure_does_not_echo_or_send_again(
    live, errors, monkeypatch, failure
):
    plugin, lookup = live
    monkeypatch.setattr(Adapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: Config()
    )
    adapter = OfficialQQAdapter(None)
    info = _bot_info("example", "synthetic", False)
    adapter.qq_config.qq_bots = [info]
    bot = Bot(adapter, info.id, info)
    posts = []

    async def request(req):
        if not req.url.path.endswith("/messages"):
            if failure == "bad-expiry" and len(posts) == 1:
                return Response(
                    200,
                    content=b'{"access_token":"test","expires_in":"private-marker"}',
                )
            return Response(200, content=b'{"access_token":"test","expires_in":1}')
        posts.append(req.json["content"])
        if len(posts) == 1:
            return Response(
                200, content=b'{"id":"10","timestamp":"2024-01-01T00:00:00Z"}'
            )
        status, code = {
            "401": (401, 40054016),
            "unknown": (400, 999999),
            "gateway": (502, 40054013),
        }[failure]
        return Response(
            status,
            content=json.dumps({"message": "private-marker", "code": code}).encode(),
        )

    adapter.request = request
    await plugin.handle_live_status(bot, _official_event())
    lookup.assert_awaited_once_with("42")
    # Only the SDK may refresh authentication and retry a 401.
    assert (
        len(posts) == {"401": 3, "unknown": 2, "gateway": 2, "bad-expiry": 1}[failure]
    )
    assert "private-marker" not in "".join(posts)
    assert len(errors) == 1
    assert "直播命令回复失败" in errors[0]
    assert {
        "401": "401",
        "unknown": "999999",
        "gateway": "502",
        "bad-expiry": "ValueError",
    }[failure] in errors[0]


async def test_live_query_error_only_returns_fixed_message(
    live, pipeline, errors, monkeypatch
):
    plugin, lookup = live
    _, bot, api, _ = pipeline
    lookup.side_effect = RuntimeError("private-marker")
    monkeypatch.setattr(plugin.live_status_cmd, "finish", AsyncMock())
    await plugin.handle_live_status(bot, _official_event())
    assert api.await_count == 2
    assert (
        api.await_args.kwargs["message"].extract_plain_text()
        == "查询直播状态失败，请稍后重试"
    )
    assert len(errors) == 1 and "RuntimeError" in errors[0]


async def test_onebot_live_reply_error_never_echoes_server_details(
    live, errors, monkeypatch
):
    plugin, _ = live
    finish = AsyncMock(
        side_effect=OneBotError(retcode=100, data={"detail": "private-marker"})
    )
    monkeypatch.setattr(plugin.live_status_cmd, "send", AsyncMock())
    monkeypatch.setattr(plugin.live_status_cmd, "finish", finish)
    event = SimpleNamespace(group_id=123, get_plaintext=lambda: "直播状态 42")
    await plugin.handle_live_status(SimpleNamespace(), event)
    finish.assert_awaited_once()
    assert len(errors) == 1 and "ActionFailed" in errors[0]


@pytest.mark.parametrize("cover", [False, True])
@pytest.mark.parametrize("status", [401, 400, 502])
async def test_video_sdk_error_does_not_trigger_generic_reply_or_another_cover(
    pipeline, errors, status, cover
):
    plugin, bot, api, set_results = pipeline
    set_results({"1": [_video(1)], "2": [_video(2)]})
    exc_type = UnauthorizedException if status == 401 else ActionFailed
    exc = exc_type(
        Response(status, content=b'{"code":999999,"message":"private-marker"}')
    )
    api.side_effect = [None, exc, None] if cover else [exc, None]
    await plugin.handle_video_commands(bot, _official_event())
    assert api.await_count == 1 + int(cover)
    assert len(errors) == 1 and str(status) in errors[0] and "999999" in errors[0]


async def test_onebot_video_send_failure_is_not_a_query_failure(pipeline, errors):
    plugin, _, _, set_results = pipeline
    set_results({"1": [_video(1)], "2": [_video(2)]}, group_id="1001")
    event = SimpleNamespace(
        group_id=1001, user_id=2001, get_plaintext=lambda: "/最新视频"
    )
    bot = SimpleNamespace(
        send_group_msg=AsyncMock(
            side_effect=[
                OneBotError(retcode=100, data={"detail": "private-marker"}),
                None,
            ]
        ),
        send=AsyncMock(),
    )
    await plugin.handle_video_commands(bot, event)
    assert bot.send_group_msg.await_count == 2
    bot.send.assert_not_awaited()
    assert [line.record["level"].name for line in errors] == ["ERROR", "WARNING"]
    assert "回复UP主 1 最新视频失败" in errors[0] and "ActionFailed" in errors[0]
    assert "UP主 2 最新视频回复未确认" in errors[1]
