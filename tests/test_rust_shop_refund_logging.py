"""Rust shop logs the committed refund once and distinguishes failed connections."""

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


async def test_rollback_cannot_log_refunded(shop, logs, monkeypatch):
    plugin, factory, _ = shop
    plugin.execute_rcon_command.side_effect = RconAuthError("private-marker")

    async def fail(*args, **kwargs):
        raise RuntimeError("settlement failed")

    monkeypatch.setattr(plugin.shop_store, "_add_points_in_session", fail)
    assert "待核实" in await _redeem(plugin)
    await _ledger(factory, 75, "pending")
    assert not logs
