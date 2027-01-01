"""Only attempted Bilibili lookups emit diagnostics, once per actual failure."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import _event
from test_bilibili_official_links import pipeline as pipeline

from shared.config.link_parser_policy import LinkParserScopePolicy
from utils.bilibili_api import DynamicFetcher, VideoApi, VideoApiManager


@pytest.fixture
def messages():
    rows = []
    sink = logger.add(
        lambda msg: rows.append(msg.record["message"]), level="WARNING", diagnose=False
    )
    try:
        yield rows
    finally:
        logger.remove(sink)


@pytest.mark.parametrize(
    "text",
    [
        "BV1xx411c7mD",
        "https://live.bilibili.com/987",
        "https://b23.tv/abc",
    ],
)
async def test_excluded_type_is_silent_even_after_redirect(text, pipeline, messages):
    plugin, snapshot, manager = pipeline
    snapshot.bilibili_cookie = ""
    plugin.reload_config()
    snapshot.link_parser_group_policies["g-openid"] = replace(
        snapshot.link_parser_group_policies["g-openid"],
        video_enabled=False,
        live_enabled=False,
    )
    redirect = manager.api.session.get.return_value.__aenter__.return_value
    redirect.url = "https://www.bilibili.com/video/BV1xx411c7mD"
    await plugin.handle_group_link(MagicMock(), _event("group", text))
    assert not messages
    manager.get_video_detail.assert_not_awaited()
    plugin.live_api_manager.get_room_and_user_info.assert_not_awaited()
    if "b23.tv" in text:
        manager.api.session.get.assert_called_once()
    else:
        manager.init.assert_not_awaited()


@pytest.mark.parametrize(
    ("link", "target"),
    [
        ("BV1xx411c7mD", "BV1xx411c7mD"),
        ("av1234", "av1234"),
        ("https://t.bilibili.com/5678", "5678"),
        ("https://live.bilibili.com/987", "987"),
    ],
)
async def test_failed_lookup_logged_once_with_target(
    link, target, pipeline, monkeypatch, messages
):
    plugin, _, manager = pipeline
    session = manager.api.session
    session.get.return_value.__aenter__.return_value.status = 503
    manager.get_video_detail = VideoApi(session).get_video_detail
    monkeypatch.setattr(plugin, "DynamicFetcher", DynamicFetcher)
    plugin.live_api_manager.get_room_and_user_info.return_value = (None, None)
    reply = await plugin._resolve_reply(
        plugin.Config(),
        link,
        LinkParserScopePolicy(
            video_enabled=True, dynamic_enabled=True, live_enabled=True
        ),
        enable_dynamic_screenshot=False,
    )
    assert reply.message is None
    assert len(messages) == 1
    assert target in messages[0]
    if target != "987":
        assert "503" in messages[0]


async def test_exception_does_not_also_report_empty_response(pipeline, messages):
    plugin, _, manager = pipeline
    manager.get_video_detail.side_effect = TimeoutError()
    await plugin._resolve_reply(
        plugin.Config(),
        "av101 https://live.bilibili.com/123",
        LinkParserScopePolicy(video_enabled=True),
        enable_dynamic_screenshot=False,
    )
    assert len(messages) == 1 and "101" in messages[0] and "123" not in messages[0]


@pytest.mark.parametrize(
    "link", ["av123", "https://live.bilibili.com/987", "https://t.bilibili.com/5678"]
)
async def test_anonymous_success_has_no_warning(link, pipeline, monkeypatch, messages):
    plugin, _, manager = pipeline
    monkeypatch.setattr(plugin, "DynamicFetcher", DynamicFetcher)
    response = manager.api.session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"code": 0, "data": {"item": {"id_str": "5678"}}}
    reply = await plugin._resolve_reply(
        plugin.Config(),
        link,
        LinkParserScopePolicy(
            video_enabled=True, live_enabled=True, dynamic_enabled=True
        ),
        enable_dynamic_screenshot=False,
    )
    assert reply.message
    assert not messages


async def test_live_lookup_failure_still_replies_with_dynamic(
    pipeline, monkeypatch, messages
):
    plugin, _, _ = pipeline
    fetcher = plugin.DynamicFetcher()
    fetcher.fetch_dynamic_detail.return_value.live_room_id = 678
    monkeypatch.setattr(plugin, "DynamicFetcher", lambda *_: fetcher)
    plugin.live_api_manager.get_room_and_user_info.return_value = (None, None)
    reply = await plugin._resolve_reply(
        plugin.Config(),
        "av111 https://t.bilibili.com/5678",
        LinkParserScopePolicy(dynamic_enabled=True, live_enabled=True),
        enable_dynamic_screenshot=False,
    )
    assert "动态标题" in reply.message.extract_plain_text()
    assert len(messages) == 1 and "678" in messages[0] and "111" not in messages[0]


async def test_missing_cookie_notice_needs_enabled_scope(
    pipeline, monkeypatch, messages
):
    plugin, snapshot, _ = pipeline
    monkeypatch.setattr(plugin, "scheduler", MagicMock())
    monkeypatch.setattr(plugin, "_register_config_reload", lambda: None)
    snapshot.bilibili_cookie = ""
    plugin.reload_config()
    snapshot.message_enabled_group_ids = []
    snapshot.message_enabled_user_ids = []
    await plugin._link_parser_startup()
    assert not messages
    snapshot.message_enabled_user_ids = ["u-openid"]
    await plugin._link_parser_startup()
    assert len(messages) == 1 and "未登录" in messages[0]


async def test_video_manager_reuse_updates_cookie_without_repeating_info(monkeypatch):
    monkeypatch.setattr(VideoApiManager, "_instance", None)
    manager = VideoApiManager()
    sessions = [MagicMock(closed=False), MagicMock(closed=False)]
    make_session = MagicMock(side_effect=sessions)
    monkeypatch.setattr(
        "utils.bilibili_api.video_api.aiohttp.ClientSession", make_session
    )
    rows = []
    sink = logger.add(lambda msg: rows.append(msg.record["message"]), level="INFO")
    try:
        await manager.init("first")
        first = manager.api
        await manager.init("second")
        assert manager.api is first
        assert manager.api.cookie == "second"
        assert len(rows) == 1
        sessions[0].closed = True
        await manager.init("third")
        assert manager.api.session is sessions[1]
        assert len(rows) == 2
    finally:
        logger.remove(sink)


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        ({"text": "private-marker"}, "缺少 id_str"),
        ({"id_str": "9000", "modules": None}, "AttributeError"),
        ({"id_str": "private-marker"}, "ValueError"),
    ],
)
async def test_invalid_dynamic_detail_only_logs_requested_id_and_reason(
    item, reason, messages
):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"code": 0, "data": {"item": item}}
    assert await DynamicFetcher(session).fetch_dynamic_detail("5678") is None
    assert messages == [f"解析动态 5678 失败: {reason}"]


async def test_detail_failure_omits_response_and_exception_text(messages):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.side_effect = [
        {"code": -352, "message": "private-marker"},
        ValueError("private-marker"),
    ]
    fetcher = DynamicFetcher(session)
    assert await fetcher.fetch_dynamic_detail("5678") is None
    assert await fetcher.fetch_dynamic_detail("1234") is None
    assert messages == [
        "获取动态 5678 失败: API code=-352",
        "获取动态 1234 异常: ValueError",
    ]


async def test_filtered_live_detail_does_not_warn(messages):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {
        "code": 0,
        "data": {"item": {"id_str": "5678", "type": "DYNAMIC_TYPE_LIVE"}},
    }
    assert await DynamicFetcher(session).fetch_dynamic_detail("5678") is None
    assert not messages


async def test_feed_parser_leaves_single_warning_to_caller(monkeypatch, messages):
    fetcher = DynamicFetcher(MagicMock())
    row = {"id_str": "5678", "modules": {"module_author": None}}
    monkeypatch.setattr(
        fetcher, "_fetch_user_dynamic_page", AsyncMock(return_value={"items": [row]})
    )
    assert await fetcher.fetch_user_dynamics("1234") is None
    assert messages == ["UP 主 1234 的动态 5678 解析失败，保留监控进度"]
