"""Check the OneBot SDK's actual reverse connection and disconnection diagnostics."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import Adapter
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import Request
from nonebot.exception import WebSocketClosed
from nonebot.log import logger
from test_log_inbound import inbound_policy as inbound_policy

from shared.logging.broadcast import LogEntry, web_broadcast_filter
from shared.onebot.lifecycle import stop_monitor_if_no_bots


@pytest.fixture
def records(inbound_policy):
    rows = []
    sink = logger.add(rows.append, level="DEBUG", colorize=True, diagnose=False)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield rows
    finally:
        logger.remove(sink)


def _connect(identity, *, authenticated=True):
    adapter = object.__new__(Adapter)
    adapter.bots = {}
    adapter.connections = {}
    adapter.driver = SimpleNamespace(_bot_connect=Mock(), _bot_disconnect=Mock())
    adapter.onebot_config = Config(onebot_v11_access_token="test-only")
    request = Request(
        "GET",
        "ws://example.invalid/onebot/v11/ws",
        headers={
            "X-Self-ID": identity,
            "Authorization": "Bearer test-only" if authenticated else "",
        },
    )
    websocket = SimpleNamespace(
        request=request,
        accept=AsyncMock(),
        receive=AsyncMock(side_effect=WebSocketClosed(1000, "peer-marker")),
        close=AsyncMock(),
    )
    return adapter, websocket


@pytest.mark.parametrize(
    "identity", ["123456789", "private-marker", "１２３４", "7" * 21]
)
async def test_reverse_ws_only_prints_bounded_numeric_ids(records, identity):
    adapter, ws = _connect(identity)
    await adapter._handle_ws(ws)
    ws.accept.assert_awaited_once()
    assert adapter.driver._bot_connect.call_args.args[0].self_id == identity
    assert adapter.driver._bot_disconnect.call_args.args[0].self_id == identity
    assert not adapter.connections and not adapter.bots

    visible = "123456789" if identity == "123456789" else "unknown"
    entries = [
        LogEntry.from_loguru_record(r.record)
        for r in records
        if web_broadcast_filter(r.record)
    ]
    assert [(e.level, e.message) for e in entries] == [
        ("INFO", f"OneBot V11 | Bot {visible} connected"),
        ("WARNING", f"OneBot V11 | WebSocket for Bot {visible} closed by peer"),
    ]
    if visible != identity:
        assert identity not in "".join(records)


@pytest.mark.parametrize("duplicate", [True, False])
async def test_reverse_ws_rejection_does_not_disclose_id(records, duplicate):
    adapter, ws = _connect("private-marker", authenticated=False)
    if duplicate:
        adapter.bots["private-marker"] = object()
    await adapter._handle_ws(ws)
    ws.accept.assert_not_awaited()
    ws.close.assert_awaited_once()
    assert ws.close.await_args.args[0] == 1008
    assert "private-marker" not in "".join(records)
    assert ("already a bot unknown" if duplicate else "Authorization") in records[0]


async def test_disconnect_hooks_do_not_repeat_untrusted_identity(monkeypatch, records):
    from test_bilibili_official_links import _load_plugin

    plugin = _load_plugin("logging_x_disconnect_identity", "x_monitor")
    records.clear()
    monkeypatch.setattr("shared.onebot.lifecycle.messaging_bots", lambda: [])
    stop = AsyncMock()
    await stop_monitor_if_no_bots(
        stop, bot_self_id="private-marker", monitor_name="动态监控"
    )
    await plugin._on_bot_disconnect(SimpleNamespace(self_id="private-marker"))
    stop.assert_awaited_once()
    assert len(records) == 2
    assert all("unknown" in line and "private-marker" not in line for line in records)
