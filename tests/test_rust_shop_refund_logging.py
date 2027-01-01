"""Rust shop logs the committed refund once and distinguishes failed connections."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules
from test_rust_shop_redemption import STEAM_ID, _ledger, _redeem
from test_rust_shop_redemption import shop as shop

from utils.rust_rcon.client import RconAuthError, RconNotSentError

_ensure_real_db_modules()


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(
        lines.append,
        level="INFO",
        filter=lambda r: r["function"] == "_deliver_redemption",
        diagnose=False,
    )
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert "private-marker" not in "".join(lines)
    assert STEAM_ID not in "".join(lines) and "giveto" not in "".join(lines)


@pytest.mark.parametrize(
    ("exc", "reason"),
    [(RconAuthError, "游戏服务器认证失败"), (RconNotSentError, "未能连接游戏服务器")],
)
async def test_connection_refund_warning_only_after_settlement(shop, logs, exc, reason):
    plugin, factory, send = shop
    plugin.execute_rcon_command.side_effect = exc("private-marker")
    assert reason in await _redeem(plugin)
    assert reason in await _redeem(plugin)
    send.assert_not_awaited()
    plugin.execute_rcon_command.assert_awaited_once()
    await _ledger(factory, 100, "refunded")
    assert len(logs) == 1 and logs[0].record["level"].name == "WARNING"
    assert logs[0].record["exception"] is None
    assert reason in logs[0] and "status=refunded" in logs[0]
    assert "bot=999 group=456 message=42 binding=7" in logs[0]


@pytest.mark.parametrize(
    ("receipt", "status", "level", "balance"),
    [
        ("giving wood x5", "confirmed", "INFO", 75),
        ("Inventory full", "refunded", "INFO", 100),
        ("private-marker", "attempted", "WARNING", 75),
    ],
)
async def test_other_outcomes_keep_their_levels(
    shop, logs, receipt, status, level, balance
):
    plugin, factory, send = shop
    send.return_value = receipt
    await _redeem(plugin)
    await _ledger(factory, balance, status)
    assert len(logs) == 1 and logs[0].record["level"].name == level
    assert ("待核实" if status == "attempted" else f"status={status}") in logs[0]


async def test_untrusted_bot_id_only_masked_in_log_not_order_key(shop, logs):
    plugin, factory, send = shop
    await _redeem(plugin, bot_id="private-marker")
    await _redeem(plugin, bot_id="private-marker")
    (row,) = await _ledger(factory, 75, "confirmed")
    assert row.bot_id == "private-marker"
    send.assert_awaited_once()
    (line,) = logs
    assert "bot=unknown" in line


async def test_rollback_cannot_log_refunded(shop, logs, monkeypatch):
    plugin, factory, _ = shop
    plugin.execute_rcon_command.side_effect = RconAuthError("private-marker")

    async def fail(*args, **kwargs):
        raise RuntimeError("settlement failed")

    monkeypatch.setattr(plugin.shop_store, "_add_points_in_session", fail)
    assert "待核实" in await _redeem(plugin)
    await _ledger(factory, 75, "pending")
    assert not logs


@pytest.mark.parametrize("when", ["before_send", "during_send"])
async def test_timeout_after_connection_respects_transport_boundary(
    shop, logs, monkeypatch, when
):
    from utils.rust_rcon import client

    plugin, factory, _ = shop
    ws = AsyncMock()
    ws.send_str.side_effect = TimeoutError("private-marker")
    session = AsyncMock()
    session.ws_connect.return_value = ws
    monkeypatch.setattr(client.aiohttp, "ClientSession", lambda: session)
    # A delayed ledger update can exhaust the timeout even after the handshake.
    now = 0
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(
        client,
        "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: clock,
            wait_for=asyncio.wait_for,
            TimeoutError=TimeoutError,
        ),
    )
    begin = plugin.shop_store.begin_delivery

    async def begin_delivery(row):
        nonlocal now
        await begin(row)
        if when == "before_send":
            now += client.DEFAULT_TIMEOUT_SECONDS + 1

    monkeypatch.setattr(plugin.shop_store, "begin_delivery", begin_delivery)
    plugin.execute_rcon_command.side_effect = client.execute_rcon_command
    reply = await _redeem(plugin)
    assert await _redeem(plugin) == reply
    session.ws_connect.assert_awaited_once()
    plugin.execute_rcon_command.assert_awaited_once()
    assert len(logs) == 1 and logs[0].record["level"].name == "WARNING"
    if when == "before_send":
        ws.send_str.assert_not_awaited()
        assert "发送前超时" in logs[0] and "发送前超时" in reply
        assert "未能连接" not in logs[0]
        await _ledger(factory, 100, "refunded")
    else:
        ws.send_str.assert_awaited_once()
        assert "待核实" in logs[0] and "待核实" in reply
        await _ledger(factory, 75, "attempted")


async def test_unexpected_settlement_error_keeps_safe_trace_and_order_key(
    shop, monkeypatch
):
    from shared.logging.broadcast import LogEntry

    plugin, factory, send = shop
    marker = "private-marker"

    async def fail_settlement(*args, **kwargs):
        try:
            raise ValueError(marker)
        except ValueError as cause:
            raise RuntimeError(marker) from cause

    monkeypatch.setattr(plugin.shop_store, "settle_redemption", fail_settlement)
    records = []
    sink = logger.add(records.append, level="ERROR", diagnose=False, backtrace=False)
    try:
        assert "待核实" in await _redeem(plugin, bot_id=marker)
        assert "待核实" in await _redeem(plugin, bot_id=marker)
    finally:
        logger.remove(sink)
    send.assert_awaited_once()
    (row,) = await _ledger(factory, 75, "attempted")
    assert row.bot_id == marker
    (line,) = records
    assert "bot=unknown" in line
    assert "Traceback" in line and "fail_settlement" in line
    assert marker not in line and "ValueError" not in line
    assert line.record["exception"].traceback is not None
    assert line.record["exception"].value.__cause__ is None
    web = LogEntry.from_loguru_record(line.record).message
    assert marker not in web
    assert "RuntimeError" in web and "fail_settlement" in web
