"""业务插件不为普通聊天刷日志，命中时也不记录用户附带的文本。"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import nonebot
import pytest
from nonebot.exception import FinishedException

from shared.config.command_aliases import default_config


@pytest.fixture(scope="module", autouse=True)
def _init_nonebot():
    try:
        nonebot.get_driver()
    except ValueError:
        nonebot.init(sqlalchemy_database_url="sqlite+aiosqlite:///:memory:")
    for name in ("nonebot_plugin_orm", "nonebot_plugin_apscheduler"):
        if name not in sys.modules:
            nonebot.load_plugin(name)


def _plugin(name, monkeypatch):
    # 其他测试可能用同名空包单独加载子模块，在独立包中测试真实入口。
    module_name = f"message_logging_{name}"
    if module_name not in sys.modules:
        path = Path(__file__).resolve().parents[1] / "plugins" / name / "__init__.py"
        spec = importlib.util.spec_from_file_location(module_name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    plugin = sys.modules[module_name]
    monkeypatch.setattr(plugin, "logger", MagicMock())
    monkeypatch.setattr(plugin, "get_config_service", MagicMock())
    return plugin


def _event(text):
    event = MagicMock(group_id=123, user_id=456)
    event.get_plaintext.return_value = text
    event.get_message.return_value = []
    event.is_tome.return_value = True
    return event


@pytest.mark.parametrize("command", ["最新动态", "置顶动态", "最新视频"])
async def test_query_only_logs_matched_metadata(monkeypatch, command):
    from utils.bilibili_api import video_api_manager

    config = MagicMock()
    if command == "最新视频":
        plugin = _plugin("video_monitor", monkeypatch)
        handler = plugin.handle_video_commands
        monkeypatch.setattr(plugin, "get_cached_config", lambda: config)
        monkeypatch.setattr(video_api_manager, "init", AsyncMock())
        monkeypatch.setattr(
            video_api_manager, "get_user_videos", AsyncMock(return_value=[])
        )
        send = AsyncMock()
        monkeypatch.setattr(plugin, "send_event_text", send)
    else:
        plugin = _plugin("dynamic_monitor", monkeypatch)
        handler = plugin.handle_dynamic_commands
        monkeypatch.setattr(plugin.Config, "from_service", lambda: config)
        monkeypatch.setattr(
            plugin.dynamic_monitor, "dynamic_monitor_instance", AsyncMock()
        )
        send = AsyncMock()
        monkeypatch.setattr(plugin, "send_event_message", send)
    monkeypatch.setattr(
        plugin, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    bot = MagicMock()
    for uids in ([], ["42"]):
        config.get_uids_by_group_id.return_value = uids
        await handler(bot, _event("普通聊天"))
    assert not plugin.logger.mock_calls
    send.assert_not_awaited()

    await handler(bot, _event(f"{command} 附带私密文本"))
    send.assert_awaited_once()
    assert "123" in str(plugin.logger.info.call_args_list)
    assert "附带私密文本" not in str(plugin.logger.mock_calls)


async def test_live_query_does_not_log_invalid_argument(monkeypatch):
    plugin = _plugin("live_monitor", monkeypatch)
    monkeypatch.setattr(
        plugin, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    monkeypatch.setattr(
        plugin, "send_matcher_reply", AsyncMock(side_effect=FinishedException)
    )
    with pytest.raises(FinishedException):
        await plugin.handle_live_status(MagicMock(), _event("直播状态 附带私密文本"))
    assert not plugin.logger.mock_calls


async def test_disabled_bilibili_parser_is_silent_in_private_chat(monkeypatch):
    plugin = _plugin("bilibili_link_parser", monkeypatch)
    monkeypatch.setattr(plugin, "get_config", MagicMock())
    monkeypatch.setattr(
        plugin,
        "resolve_link_parser_policy",
        MagicMock(return_value=plugin.LinkParserScopePolicy()),
    )
    event = _event("私聊 https://b23.tv/abc")
    event.group_id = None
    await plugin.handle_private_link(MagicMock(), event)
    assert not plugin.logger.mock_calls
    event.get_plaintext.assert_not_called()


@pytest.mark.parametrize(
    "name, link, downstream",
    [
        ("bilibili", "BV1xx411c7mD", "_resolve_and_reply"),
        ("bilibili", "av123", "_resolve_and_reply"),
        (
            "bilibili",
            "https://www.bilibili.com/video/BV1xx411c7mD?p=2",
            "_resolve_and_reply",
        ),
        ("bilibili", "https://live.bilibili.com/42", "_resolve_and_reply"),
        ("bilibili", "https://t.bilibili.com/42", "_resolve_and_reply"),
        ("bilibili", "https://b23.tv/abc", "_resolve_and_reply"),
        ("bilibili", "https://bili2233.cn/abc", "_resolve_and_reply"),
        ("douyin", "https://v.douyin.com/abc/", "_download_and_reply"),
        ("x", "https://x.com/example/status/42", "_fetch_and_reply"),
    ],
)
async def test_link_parser_logs_metadata_without_preview(
    monkeypatch, name, link, downstream
):
    plugin = _plugin(f"{name}_link_parser", monkeypatch)
    prefix = "" if name == "bilibili" else f"{name}_"
    handler = getattr(plugin, f"handle_group_{prefix}link")
    resolve = MagicMock()
    monkeypatch.setattr(plugin, f"resolve_{prefix}link_parser_policy", resolve)
    monkeypatch.setattr(plugin, "get_config", MagicMock())
    reply = AsyncMock()
    monkeypatch.setattr(plugin, downstream, reply)
    bot = MagicMock()
    for text in ("", "普通聊天", "123"):
        await handler(bot, _event(text))
    assert not plugin.logger.mock_calls
    reply.assert_not_awaited()

    text = f"{link} 附带私密文本"
    await handler(bot, _event(text))
    reply.assert_awaited_once()
    assert reply.await_args.args[3] == text
    assert "456" in str(plugin.logger.debug.call_args_list)
    assert "附带私密文本" not in str(plugin.logger.mock_calls)
    assert link not in str(plugin.logger.mock_calls)
