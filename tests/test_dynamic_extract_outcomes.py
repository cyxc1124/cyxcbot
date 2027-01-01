"""Dynamic extraction must not turn an upstream failure into an empty post."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_dynamic_api_live_parse import _live_share_item
from test_dynamic_extract_reply import DYNAMIC_ID, _event

from shared.config.command_aliases import default_config
from shared.config.message_templates import DynamicMessageTemplates


@pytest.mark.parametrize(
    ("status", "payload", "outcome"),
    [
        (503, None, "failed"),
        (200, {"code": -352, "message": "private-marker"}, "failed"),
        (200, {"code": 0, "data": {}}, "failed"),
        (200, {"code": 0, "data": {"item": {"type": "DYNAMIC_TYPE_WORD"}}}, "failed"),
        (200, {"code": 0, "data": {"item": {"id_str": DYNAMIC_ID}}}, "empty"),
        (200, {"code": 0, "data": {"item": _live_share_item()}}, "empty"),
        (
            200,
            {
                "code": 0,
                "data": {
                    "item": {
                        "id_str": DYNAMIC_ID,
                        "type": "DYNAMIC_TYPE_DRAW",
                        "modules": {
                            "module_dynamic": {
                                "major": {
                                    "draw": {
                                        "items": [
                                            {"src": "https://example.invalid/1.jpg"}
                                        ]
                                    }
                                }
                            }
                        },
                    }
                },
            },
            "success",
        ),
    ],
)
async def test_extract_reports_actual_fetch_outcome(
    monkeypatch, status, payload, outcome
):
    from plugins.dynamic_monitor import dynamic_extract as extract

    response = SimpleNamespace(status=status, json=AsyncMock(return_value=payload))
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    client = MagicMock()
    client.return_value.__aenter__.return_value = session
    monkeypatch.setattr(extract.aiohttp, "ClientSession", client)
    monkeypatch.setattr(extract, "_subscription_allowed", lambda _: True)
    monkeypatch.setattr(extract, "get_config_service", MagicMock())
    monkeypatch.setattr(
        extract, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    monkeypatch.setattr(
        "shared.config.command_aliases.command_prefixes", lambda: frozenset({"/"})
    )
    config = SimpleNamespace(
        bilibili_cookie="synthetic",
        message_templates=DynamicMessageTemplates(
            extract="success {images}", extract_empty="empty", extract_failed="failed"
        ),
    )
    monkeypatch.setattr(extract.Config, "from_service", lambda: config)
    bot = SimpleNamespace(
        self_id="999", send_group_msg=AsyncMock(return_value={"message_id": 12})
    )
    logs = []
    sink = logger.add(logs.append, level="INFO", diagnose=False)
    try:
        await extract.handle_group_dynamic_extract(bot, _event(f"/提取{DYNAMIC_ID}"))
    finally:
        logger.remove(sink)
    session.get.assert_called_once()
    bot.send_group_msg.assert_awaited_once()
    reply = bot.send_group_msg.await_args.kwargs["message"]
    assert reply.extract_plain_text().startswith(outcome)
    assert len(reply["image"]) == int(outcome == "success")
    assert "private-marker" not in "".join(logs)
    assert sum(line.record["level"].no >= 30 for line in logs) == int(
        outcome == "failed"
    )
    assert ("已回复动态" in "".join(logs)) == (outcome != "failed")
