"""Tests for Rust give RCON response parsing."""

from __future__ import annotations

import pytest

from utils.rust_rcon.give import (
    classify_give_receipt,
    normalize_give_quantity,
    parse_give_rejection,
    parse_quantity_token,
)


def test_parse_give_rejection_player_offline() -> None:
    assert parse_give_rejection("Couldn't find player!") == "玩家不在线"


def test_parse_give_rejection_invalid_item() -> None:
    assert parse_give_rejection("Invalid Item!") == "物品 ID 无效"


def test_parse_give_rejection_inventory_full() -> None:
    assert parse_give_rejection("Couldn't give item (inventory full?)") == "背包已满"


def test_parse_give_rejection_give_item_other_reason() -> None:
    assert parse_give_rejection("Couldn't give item (unknown reason)") == "物品发放失败"


def test_parse_give_rejection_success() -> None:
    assert parse_give_rejection("giving wood x5") is None
    assert parse_give_rejection("") is None


@pytest.mark.parametrize(
    "response,outcome,reason",
    [
        ("giving wood x5", "confirmed", ""),
        (" GAVE 5 x 木头\n", "confirmed", ""),
        ("Gave Alice 5 x Wood", "confirmed", ""),
        ("Couldn't find player!", "rejected", "玩家不在线"),
        ("Invalid Item!", "rejected", "物品 ID 无效"),
        ("INVENTORY FULL", "rejected", "背包已满"),
        ("Couldn't give item (inventory full?)", "rejected", "背包已满"),
        ("Couldn't give item (unknown reason)", "rejected", "物品发放失败"),
        ("", "unknown", ""),
        ("(无输出)", "unknown", ""),
        ("Unknown command 'giveto'", "unknown", ""),
        ("Giving Invalid Item 5 x wood", "unknown", ""),
        ("Invalid Item!\nGave Alice 5 x Wood", "unknown", ""),
        ("not an invalid item", "unknown", ""),
    ],
)
def test_classify_give_receipt(response, outcome, reason) -> None:
    assert classify_give_receipt(response, "wood", "木头", 5) == (outcome, reason)


def test_parse_quantity_token() -> None:
    assert parse_quantity_token("5") == 5
    assert parse_quantity_token("0") == 0
    assert parse_quantity_token("1.5") is None
    assert parse_quantity_token("-1") is None


def test_normalize_give_quantity() -> None:
    assert normalize_give_quantity(0) == 0
    assert normalize_give_quantity(10) == 10
    with pytest.raises(ValueError, match="小数"):
        normalize_give_quantity(1.5)
    with pytest.raises(ValueError, match="负数"):
        normalize_give_quantity(-1)
