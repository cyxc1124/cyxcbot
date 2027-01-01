"""Rust shop delivery across OneBot redelivery and interrupted RCON calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.exception import FinishedException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from shared.config.rust_rcon import RustRconBindingRecord
from tests.db_test_helpers import ensure_real_db_modules
from utils.rust_rcon.client import RconAuthError, RconError, RconNotSentError

STEAM_ID = "76561198000000000"


@pytest.fixture
async def shop(tmp_path, monkeypatch):
    ensure_real_db_modules()
    import plugins.rust_player as plugin
    from shared.db.base import Model
    from shared.db.models import RustPlayerPoints, RustShopItem, RustSteamBinding

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'shop.db'}", poolclass=NullPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Model.metadata.create_all)
        async with factory.begin() as db:
            db.add_all(
                [
                    RustSteamBinding(user_id="123", steam_id=STEAM_ID),
                    RustPlayerPoints(group_id="456", user_id="123", points=100),
                    RustShopItem(item_id="wood", name="木头", points_cost=5),
                ]
            )
        monkeypatch.setattr(plugin.store, "get_session", factory)
        monkeypatch.setattr(plugin.shop_store, "get_session", factory)
        monkeypatch.setattr(
            plugin.rust_player_cmd, "finish", AsyncMock(side_effect=FinishedException)
        )
        send = AsyncMock(return_value="giving wood x5")

        async def execute(*args, before_send, **kwargs):
            await before_send()
            return await send(*args, **kwargs)

        monkeypatch.setattr(
            plugin, "execute_rcon_command", AsyncMock(side_effect=execute)
        )
        yield plugin, factory, send
    finally:
        await engine.dispose()


async def _redeem(plugin, message_id=42, *, bot_id="999", quantity=5):
    snap = SimpleNamespace(
        rust_rcon_bindings=[RustRconBindingRecord(7, "east", "localhost", 28016, "")],
        rust_checkin_rcon_binding_id=7,
    )
    with pytest.raises(FinishedException):
        await plugin._handle_shop_redeem(
            "456", "123", "wood", quantity, snap, bot_id=bot_id, message_id=message_id
        )
    return str(plugin.rust_player_cmd.finish.await_args.args[0])


async def _ledger(factory, expected_points, *statuses):
    from shared.db.models import RustPlayerPoints, RustShopRedemption

    async with factory() as db:
        assert (
            await db.get(RustPlayerPoints, ("456", "123"))
        ).points == expected_points
        rows = (await db.scalars(select(RustShopRedemption))).all()
        assert [row.status for row in rows] == list(statuses)
        return rows


async def test_concurrent_redemption_and_replay_charge_and_send_once(shop):
    plugin, factory, rcon = shop
    await asyncio.gather(_redeem(plugin), _redeem(plugin))
    assert "兑换成功" in await _redeem(plugin)
    rcon.assert_awaited_once()
    assert rcon.await_args.args[3] == f"giveto {STEAM_ID} wood 5"
    (row,) = await _ledger(factory, 75, "confirmed")
    assert (row.bot_id, row.group_id, row.message_id) == ("999", "456", "42")
    assert (row.steam_id, row.binding_id, row.binding_alias) == (STEAM_ID, 7, "east")
    assert (row.item_id, row.quantity, row.total_cost) == ("wood", 5, 25)


async def test_distinct_messages_and_bots_are_independent(shop):
    plugin, factory, rcon = shop
    await _redeem(plugin)
    await _redeem(plugin, message_id=43)
    await _redeem(plugin, bot_id="888")
    assert rcon.await_count == 3
    await _ledger(factory, 25, "confirmed", "confirmed", "confirmed")


@pytest.mark.parametrize("error", [RconAuthError, RconNotSentError])
async def test_rcon_connection_failure_refunds_once(shop, error):
    plugin, factory, send = shop
    plugin.execute_rcon_command.side_effect = error("disconnected")
    await _redeem(plugin)
    assert "退回" in await _redeem(plugin)
    plugin.execute_rcon_command.assert_awaited_once()
    send.assert_not_awaited()
    await _ledger(factory, 100, "refunded")


@pytest.mark.parametrize("outcome", ["reject", "timeout", "cancel"])
async def test_replay_after_delivery_attempt_never_retries_or_refunds_twice(
    shop, outcome
):
    plugin, factory, rcon = shop
    if outcome == "reject":
        rcon.return_value = "Couldn't give item (inventory full?)"
    else:
        rcon.side_effect = {
            "timeout": RconError("timeout"),
            "cancel": asyncio.CancelledError(),
        }[outcome]
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await _redeem(plugin)
    else:
        await _redeem(plugin)
    reply = await _redeem(plugin)
    rcon.assert_awaited_once()
    if outcome == "reject":
        assert "退回" in reply
        await _ledger(factory, 100, "refunded")
    else:
        assert "核实" in reply
        await _ledger(factory, 75, "attempted")


async def test_interrupted_before_delivery_preserves_pending_charge(shop, monkeypatch):
    plugin, factory, rcon = shop
    with monkeypatch.context() as patch:
        patch.setattr(
            plugin.shop_store,
            "begin_delivery",
            AsyncMock(side_effect=asyncio.CancelledError),
        )
        with pytest.raises(asyncio.CancelledError):
            await _redeem(plugin)
    await _ledger(factory, 75, "pending")
    await _redeem(plugin)
    rcon.assert_not_awaited()
    await _ledger(factory, 75, "pending")


async def test_insufficient_points_replay_after_credit_does_not_spend(shop):
    plugin, factory, rcon = shop
    await _redeem(plugin, quantity=21)
    rcon.assert_not_awaited()
    await _ledger(factory, 100, "declined")
    await plugin.store.set_group_points("456", "123", 200)
    assert "积分不足" in await _redeem(plugin, quantity=21)
    rcon.assert_not_awaited()
    await _ledger(factory, 200, "declined")


@pytest.mark.parametrize(
    "response",
    [
        "",
        "(无输出)",
        "unknown",
        "giving wood x7",
        "giving stone x5",
        "Giving failed: 5 x wood",
        "Giving 76561198000000001 5 x wood",
        "giving wood x5\ninventory full",
        "Invalid item!\nGave\t5 x wood",
        "Unknown result: inventory full check unavailable",
        "Couldn't find player!\nUnknown command",
    ],
)
async def test_uncertain_receipt_is_not_automatically_settled(shop, response):
    plugin, factory, send = shop
    send.return_value = response
    assert "核实" in await _redeem(plugin)
    assert "核实" in await _redeem(plugin)
    send.assert_awaited_once()
    plugin.execute_rcon_command.assert_awaited_once()
    await _ledger(factory, 75, "attempted")


@pytest.mark.parametrize(
    "status,expected",
    [
        (f'{STEAM_ID} "Alice" 20 120s', "confirmed"),
        ('76561198000000001 "Alice" 20 120s', "attempted"),
        (f'{STEAM_ID} "Alice" 20 120s\n76561198000000001 "ALICE" 10 90s', "attempted"),
        ("", "attempted"),
        (RconNotSentError("no connection"), "attempted"),
        (RconAuthError("rejected"), "attempted"),
        (TimeoutError(), "attempted"),
    ],
)
async def test_named_receipt_checks_same_server_once(shop, status, expected):
    plugin, factory, send = shop
    send.return_value = "Gave Alice 5 x Wood"
    give = plugin.execute_rcon_command.side_effect

    async def respond(*args, **kwargs):
        if args[3] == "status":
            if isinstance(status, Exception):
                raise status
            return status
        return await give(*args, **kwargs)

    plugin.execute_rcon_command.side_effect = respond
    reply = await _redeem(plugin)
    assert ("兑换成功" if expected == "confirmed" else "核实") in reply
    assert await _redeem(plugin) == reply
    send.assert_awaited_once()
    delivery, lookup = plugin.execute_rcon_command.await_args_list
    assert delivery.args[:3] == lookup.args[:3]
    assert lookup.args[3] == "status"
    await _ledger(factory, 75, expected)


async def test_matching_steam_id_does_not_require_status_lookup(shop):
    plugin, factory, send = shop
    send.return_value = f"Gave {STEAM_ID} 5 x Wood"
    assert "兑换成功" in await _redeem(plugin)
    plugin.execute_rcon_command.assert_awaited_once()
    await _ledger(factory, 75, "confirmed")


async def test_redemption_and_debit_roll_back_together(shop, monkeypatch):
    plugin, factory, send = shop
    deduct = plugin.shop_store.deduct_group_points

    async def interrupt(*args):
        await deduct(*args)
        raise RuntimeError("interrupted debit")

    monkeypatch.setattr(plugin.shop_store, "deduct_group_points", interrupt)
    with pytest.raises(RuntimeError, match="interrupted debit"):
        await _redeem(plugin)
    send.assert_not_awaited()
    await _ledger(factory, 100)


async def test_refund_and_marker_roll_back_together(shop, monkeypatch):
    plugin, factory, send = shop
    send.return_value = "Invalid Item!"
    credit = plugin.shop_store._add_points_in_session

    async def interrupt(*args):
        await credit(*args)
        raise RuntimeError("interrupted credit")

    monkeypatch.setattr(plugin.shop_store, "_add_points_in_session", interrupt)
    assert "核实" in await _redeem(plugin)
    assert "核实" in await _redeem(plugin)
    send.assert_awaited_once()
    await _ledger(factory, 75, "attempted")


async def test_replay_uses_original_receipt_after_shop_item_deleted(shop):
    plugin, factory, send = shop
    original = await _redeem(plugin)
    assert "兑换成功" in original
    item = await plugin.shop_store.find_shop_item_by_identifier("wood")
    await plugin.shop_store.delete_shop_item(item.id)
    assert await _redeem(plugin) == original
    send.assert_awaited_once()
    await _ledger(factory, 75, "confirmed")
