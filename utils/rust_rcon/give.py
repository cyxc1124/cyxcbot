"""Parse Rust server ``give`` RCON responses."""

from __future__ import annotations

import re
from typing import Literal

# Substrings from Rust console (case-insensitive match).
_GIVE_FAILURE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("couldn't find player", "玩家不在线"),
    ("invalid item", "物品 ID 无效"),
    ("inventory full", "背包已满"),
    ("couldn't give item", "物品发放失败"),
)

# A phrase in a longer diagnostic is useful to the probe but cannot justify a refund.
_GIVE_REJECTION_LINE = re.compile(
    r"(?:couldn't find player|invalid item|inventory full|"
    r"couldn't give item(?: \((?:inventory full|unknown reason)\??\))?)[!.]?"
)

_QUANTITY_TOKEN_RE = re.compile(r"^\d+$")


def normalize_give_quantity(quantity: int) -> int:
    """Validate give amount: non-negative integer, not a decimal."""
    if isinstance(quantity, bool):
        raise ValueError("物品数量格式无效")
    if isinstance(quantity, float) and not quantity.is_integer():
        raise ValueError("物品数量不能为小数")
    value = int(quantity)
    if value < 0:
        raise ValueError("物品数量不能为负数")
    return value


def parse_quantity_token(raw: str) -> int | None:
    """Return a non-negative int quantity token, or None if not a plain integer."""
    token = str(raw).strip()
    if not _QUANTITY_TOKEN_RE.fullmatch(token):
        return None
    return int(token)


def parse_give_rejection(response: str) -> str | None:
    """Return user-facing failure reason when give was rejected, else None."""
    text = (response or "").strip()
    if not text:
        return None
    lowered = text.lower()
    for needle, message in _GIVE_FAILURE_PATTERNS:
        if needle in lowered:
            return message
    return None


def named_give_recipient(
    response: str, item_id: str, item_name: str, quantity: int
) -> str | None:
    """Only a candidate for a player lookup, never proof of delivery."""
    text = response.strip()
    if len(text.splitlines()) != 1 or parse_give_rejection(text):
        return None
    match = re.fullmatch(
        rf"(?:giving|gave) ([\w.\[\] -]+) {quantity} x "
        rf"(?:{re.escape(item_id)}|{re.escape(item_name)})",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    name = match[1]
    if name.isdecimal() or name != name.strip():
        return None
    return name


def is_give_confirmation(
    response: str,
    item_id: str,
    item_name: str,
    quantity: int,
    *,
    recipient: str | None = None,
) -> bool:
    """Match an exact item/count, optionally preceded by a verified recipient."""
    text = response.strip().casefold()
    if len(text.splitlines()) != 1 or not text.startswith(("giving ", "gave ")):
        return False
    detail = text.split(maxsplit=1)[1]
    for item in (item_id.casefold(), item_name.casefold()):
        if detail in (f"{item} x{quantity}", f"{quantity} x {item}"):
            return True
        if recipient and detail == f"{recipient.casefold()} {quantity} x {item}":
            return True
    return False


def classify_give_receipt(
    response: str,
    item_id: str,
    item_name: str,
    quantity: int,
    *,
    recipient: str | None = None,
) -> tuple[Literal["confirmed", "rejected", "unknown"], str]:
    """Classify a shop receipt and return a refund reason only for a clear rejection."""
    text = response.strip().casefold()
    if len(text.splitlines()) != 1:
        return "unknown", ""
    rejection = parse_give_rejection(text)
    if rejection:
        if _GIVE_REJECTION_LINE.fullmatch(text):
            return "rejected", rejection
        return "unknown", ""
    if is_give_confirmation(text, item_id, item_name, quantity, recipient=recipient):
        return "confirmed", ""
    return "unknown", ""
