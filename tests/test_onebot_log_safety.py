"""Only report controlled status information from OneBot operations."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.log import logger
from test_plugin_message_logging import _init_nonebot as _init_nonebot
from test_plugin_message_logging import _plugin

from shared.onebot.diagnostics import api_error

_MARKER = "private-receipt-marker"


@pytest.fixture
def messages():
    records = []
    sink = logger.add(records.append, level="DEBUG", diagnose=False)
    try:
        yield records
    finally:
        logger.remove(sink)
        assert _MARKER not in "".join(records)


@pytest.mark.parametrize("bad", [True, 1.5, 2**40, "100\n" + _MARKER, {"x": _MARKER}])
def test_untrusted_codes_are_not_rendered(bad):
    assert api_error(ActionFailed(retcode=bad)) == "ActionFailed retcode=unknown"


@pytest.mark.parametrize("identity", ["123", _MARKER])
async def test_roster_and_login_error_summaries(monkeypatch, messages, identity):
    from admin.services import connection_status, onebot_bridge

    bot = SimpleNamespace(
        self_id=identity,
        call_api=AsyncMock(
            side_effect=[
                ActionFailed(retcode=1200, data={"groups": _MARKER}),
                ActionFailed(retcode="100", wording=_MARKER),
                TimeoutError(_MARKER),
            ]
        ),
    )
    monkeypatch.setattr(onebot_bridge, "_onebot_bots", lambda: {identity: bot})
    monkeypatch.setattr(connection_status, "iter_onebot_bots", lambda: [bot])
    assert await onebot_bridge.get_onebot_groups() == ([], "incomplete")
    assert await onebot_bridge.get_onebot_friends() == ([], "incomplete")
    status = await connection_status.get_qq_connection_status()
    assert status["bots"] == [{"qq": identity, "nickname": None}]
    visible = "unknown" if identity == _MARKER else identity
    assert any(
        f"从机器人 {visible} 获取群列表失败" in row and "retcode=1200" in row
        for row in messages
    )
    assert any(
        f"从机器人 {visible} 获取好友列表失败" in row and "retcode=100" in row
        for row in messages
    )
    assert any(
        f"get_login_info failed for {visible}: TimeoutError" in row for row in messages
    )


@pytest.mark.parametrize("platform", ["bilibili", "douyin", "x"])
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (ActionFailed(retcode=1200, message=_MARKER), "ActionFailed retcode=1200"),
        (TimeoutError(_MARKER), "TimeoutError"),
        ({"retcode": "101", "data": _MARKER}, "segment=2/2 retcode=101"),
        ({"message_id": _MARKER}, "batches=2"),
    ],
)
async def test_link_receipts(monkeypatch, messages, platform, outcome, expected):
    plugin = _plugin(platform + "_link_parser", monkeypatch)
    monkeypatch.setattr(plugin, "logger", logger)
    bot = MagicMock()
    event = SimpleNamespace(group_id=123, user_id=456)
    config = plugin.Config()
    receipts = [{"message_id": -123}, outcome]
    if platform == "bilibili":
        send = AsyncMock(return_value=receipts)
        if isinstance(outcome, Exception):
            send.side_effect = outcome
        monkeypatch.setattr(plugin, "send_batches", send)
        await plugin._resolve_and_reply(
            bot,
            event,
            config,
            "",
            plugin.LinkParserScopePolicy(),
            enable_dynamic_screenshot=False,
            selection=plugin._ResolvedReply(message=plugin.Message("test")),
        )
        send.assert_awaited_once()
    else:
        monkeypatch.setattr(plugin, "ensure_shared_media_dir", MagicMock())
        monkeypatch.setattr(plugin, "reply_batches", lambda _: ["first", "second"])
        send = AsyncMock(side_effect=receipts)
        monkeypatch.setattr(plugin, "send_event_message", send)
        if platform == "x":
            monkeypatch.setattr(plugin, "create_session", lambda *_: AsyncMock())
            monkeypatch.setattr(plugin, "XApiClient", lambda *_: AsyncMock())
            monkeypatch.setattr(
                plugin, "extract_x_tweet_ids", AsyncMock(return_value=["42"])
            )
            monkeypatch.setattr(
                plugin, "materialize_tweet_media", AsyncMock(return_value=[])
            )
            monkeypatch.setattr(plugin, "build_x_link_message", MagicMock())
            await plugin._fetch_and_reply(bot, event, config, "")
        else:
            result = SimpleNamespace(items=[], file_path=None, aweme_id="42")
            monkeypatch.setattr(
                plugin, "resolve_and_download", AsyncMock(return_value=result)
            )
            monkeypatch.setattr(plugin, "build_douyin_link_message", MagicMock())
            await plugin._download_and_reply(bot, event, config, "")
        assert send.await_count == 2

    matching = [row for row in messages if expected in row and "链接解析" in row]
    assert len(matching) == 1
    assert matching[0].record["exception"] is None


@pytest.mark.parametrize("raises", [True, False])
async def test_video_cover_fallback_log(monkeypatch, messages, raises):
    plugin = _plugin("bilibili_link_parser", monkeypatch)
    sender = sys.modules[plugin.__name__ + ".video_send"]
    failure = (
        ActionFailed(retcode=1200, wording=_MARKER)
        if raises
        else [{"retcode": 1200, "message": _MARKER}]
    )
    cover = [{"message_id": 42}]
    send = AsyncMock(side_effect=[failure, cover])
    monkeypatch.setattr(sender, "send_batches", send)
    monkeypatch.setattr(sender, "build_video_link_message", MagicMock())
    monkeypatch.setattr(sender, "reply_batches", lambda reply: [reply])
    result = await sender.send_video_with_cover_fallback(
        MagicMock(),
        SimpleNamespace(user_id=456),
        video=MagicMock(),
        video_path=MagicMock(),
        templates=MagicMock(),
    )
    assert result == cover and send.await_count == 2
    assert any(
        "target=private" in row and "retcode=1200" in row and "降级" in row
        for row in messages
    )


@pytest.mark.parametrize("platform", ["bilibili", "douyin", "x"])
def test_media_construction_omits_paths_and_exceptions(platform, monkeypatch, messages):
    plugin = _plugin(platform + "_link_parser", monkeypatch)
    sender = sys.modules[plugin.__name__ + ".sender"]
    path = MagicMock()
    path.__str__.return_value = _MARKER
    path.stat.side_effect = OSError(_MARKER)
    assert list(sender._video_parts(path)) == []
    assert any("视频段失败" in row and "OSError" in row for row in messages)


async def test_partial_video_success_never_resends_cover(monkeypatch):
    plugin = _plugin("bilibili_link_parser", monkeypatch)
    sender = sys.modules[plugin.__name__ + ".video_send"]
    partial = [{"message_id": -33}, {"retcode": 1200}]
    send = AsyncMock(return_value=partial)
    monkeypatch.setattr(sender, "send_batches", send)
    monkeypatch.setattr(sender, "build_video_link_message", MagicMock())
    monkeypatch.setattr(sender, "reply_batches", lambda reply: [reply])
    result = await sender.send_video_with_cover_fallback(
        MagicMock(),
        SimpleNamespace(user_id=456),
        video=MagicMock(),
        video_path=MagicMock(),
        templates=MagicMock(),
    )
    assert result == partial
    send.assert_awaited_once()


@pytest.mark.parametrize("confirmed", [True, False])
async def test_official_media_refusal_continues_without_duplicate_warning(
    monkeypatch, messages, confirmed
):
    from shared.adapter.qq_errors import note_qq_api_error

    plugin = _plugin("bilibili_link_parser", monkeypatch)
    sender = sys.modules[plugin.__name__ + ".video_send"]
    monkeypatch.setattr(plugin, "logger", logger)
    for module in (plugin, sender):
        monkeypatch.setattr(module, "is_official_qq_bot", lambda _: True)
        monkeypatch.setattr(module, "official_reply_remaining", lambda _: 5)
    calls = []

    async def send(bot, event, message):
        calls.append(message[0].type)
        if message[0].type == "image":
            error = SimpleNamespace(code=304080, message=_MARKER)
            raise note_qq_api_error(error, target="group")
        return {"ok": True} if confirmed else None

    monkeypatch.setattr(sender, "send_event_message", send)
    reply = plugin.Message(
        [
            plugin.MessageSegment.image("https://example.invalid/cover.jpg"),
            plugin.MessageSegment.text("caption"),
        ]
    )
    await plugin._resolve_and_reply(
        MagicMock(),
        SimpleNamespace(group_id=123, user_id=456),
        plugin.Config(),
        "",
        plugin.LinkParserScopePolicy(),
        enable_dynamic_screenshot=False,
        selection=plugin._ResolvedReply(message=reply),
    )
    assert calls == ["image", "text"]
    warnings = [
        row.record["message"] for row in messages if row.record["level"].no >= 30
    ]
    assert len(warnings) == (1 if confirmed else 2)
    assert "304080" in warnings[0]
    assert not any("已回复 B 站" in row for row in messages)
    if not confirmed:
        assert "segment=2/2" in warnings[1]


@pytest.mark.parametrize("platform", ["x", "douyin"])
async def test_official_mixed_media_success_reports_batches(
    platform, messages, monkeypatch
):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    plugin = _plugin(platform + "_link_parser", monkeypatch)
    monkeypatch.setattr(plugin, "logger", logger)
    monkeypatch.setattr(plugin, "is_official_qq_bot", lambda _: True)
    monkeypatch.setattr(plugin, "official_reply_remaining", lambda _: 5)
    monkeypatch.setattr(plugin, "ensure_shared_media_dir", MagicMock())
    reply = Message(
        [
            MessageSegment.image("https://example.invalid/image.jpg"),
            MessageSegment.text("caption"),
        ]
    )
    send = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(plugin, "send_event_message", send)
    bot, event = MagicMock(), SimpleNamespace(group_id=123, user_id=456)
    if platform == "x":
        monkeypatch.setattr(plugin, "create_session", lambda *_: AsyncMock())
        monkeypatch.setattr(plugin, "XApiClient", lambda *_: AsyncMock())
        monkeypatch.setattr(
            plugin, "extract_x_tweet_ids", AsyncMock(return_value=["42"])
        )
        monkeypatch.setattr(
            plugin, "materialize_tweet_media", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(
            plugin, "build_x_link_message", MagicMock(return_value=reply)
        )
        await plugin._fetch_and_reply(bot, event, plugin.Config(), "")
    else:
        result = SimpleNamespace(items=[], file_path=None, aweme_id="42")
        monkeypatch.setattr(
            plugin, "resolve_and_download", AsyncMock(return_value=result)
        )
        monkeypatch.setattr(
            plugin, "build_douyin_link_message", MagicMock(return_value=reply)
        )
        monkeypatch.setattr(
            plugin, "prepare_official_reply", AsyncMock(return_value=(reply, []))
        )
        await plugin._download_and_reply(bot, event, plugin.Config(), "")

    send.assert_awaited_once()
    assert len(send.await_args.args[2]) == 2
    assert any("batches=1" in line for line in messages)
    assert not any("segments=1" in line for line in messages)
