"""One guest-mode warning across startup and repeated requests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_douyin_official_links import _event
from test_douyin_official_links import native_plugin as native_plugin

from shared.config.douyin_link_parser_policy import DouyinLinkParserGroupPolicyRecord
from shared.config.types import AppConfigSnapshot
from utils.douyin_api import resolve, validate_cookie_header

COMPLETE = "ttwid=a;odin_tt=b;passport_csrf_token=c;UIFID=d"


@pytest.fixture
def notices():
    messages = []
    sink = logger.add(
        lambda m: messages.append(m.record["message"]),
        level="INFO",
        filter=lambda r: "Cookie" in r["message"] or "msToken" in r["message"],
    )
    try:
        yield messages
    finally:
        logger.remove(sink)


def test_validation_is_silent(notices):
    assert not validate_cookie_header("")
    assert not validate_cookie_header("ttwid=sample-placeholder")
    assert validate_cookie_header(COMPLETE)
    assert notices == []


@pytest.mark.parametrize("initial", ["", "ttwid=sample-placeholder"])
async def test_one_hint_per_guest_period(native_plugin, monkeypatch, notices, initial):
    m = native_plugin
    cfg = SimpleNamespace(douyin_cookie=initial)
    snap = AppConfigSnapshot(message_group_restrict=False)
    event = _event("group")
    key = event.group_openid
    snap.douyin_link_parser_group_policies[key] = DouyinLinkParserGroupPolicyRecord(
        key, True
    )
    service = MagicMock()
    service.get_snapshot.return_value = snap
    monkeypatch.setattr(m, "get_config_service", lambda: service)
    monkeypatch.setattr(m, "get_config", lambda: cfg)
    monkeypatch.setattr(m, "reload_config", lambda: cfg)
    monkeypatch.setattr(
        m,
        "collect_message_text",
        lambda _: "https://www.douyin.com/video/1234567890123456789",
    )
    send = AsyncMock()
    monkeypatch.setattr(m, "_download_and_reply", send)
    await m._douyin_link_parser_startup()
    for _ in range(4):
        await m._handle_douyin_link_message(MagicMock(), event)
    assert send.await_count == 4
    assert len(notices) == 1
    assert "sample-placeholder" not in notices[0]
    await m._on_config_reload(snap)
    await m._handle_douyin_link_message(MagicMock(), event)
    assert sum("游客" in x for x in notices) == 1
    cfg.douyin_cookie = COMPLETE
    await m._on_config_reload(snap)
    cfg.douyin_cookie = ""
    await m._on_config_reload(snap)
    await m._handle_douyin_link_message(MagicMock(), event)
    assert sum("游客" in x for x in notices) == 2


async def test_resolver_does_not_repeat_cookie_warning(monkeypatch, notices):
    client = MagicMock()
    client.return_value.__aenter__.return_value.get_video_detail = AsyncMock(
        return_value=None
    )
    monkeypatch.setattr(resolve, "DouyinAPIClient", client)
    with pytest.raises(resolve.DouyinResolveError, match="获取作品详情失败"):
        await resolve.resolve_and_download(
            "https://www.douyin.com/video/1234567890123456789", ""
        )
    assert notices == []
