"""Target ID routing. ponytail: no platform column; all-digit openid would collide."""

import re


def live_room_number(room_id: str) -> str | None:
    """Compare Bilibili room numbers without changing the stored source key."""
    if not room_id.isascii() or not room_id.isdecimal():
        return None
    return room_id.lstrip("0") or None


def is_numeric_qq_id(target_id: str) -> bool:
    return str(target_id).strip().isdigit()


def onebot_target_ids(target_ids: list[str]) -> list[str]:
    """官方群/C2C 仅支持被动回复，不参与后台主动投递。"""
    return [target_id for target_id in target_ids if is_numeric_qq_id(target_id)]


def is_qq_user_id(user_id: str) -> bool:
    return re.fullmatch(r"(?:[0-9]+|[A-Za-z0-9_-]{8,64})", user_id.strip()) is not None


def normalize_target_id(value: str) -> str:
    """Use the OneBot wire ID as the subscription and rate-limit key."""
    text = str(value).strip()
    if text.isascii() and text.isdigit():
        return text.lstrip("0") or "0"
    return str(int(text)) if text.isdecimal() and len(text) <= 128 else text


def normalize_target_ids(values: list[str]) -> list[str]:
    return list(dict.fromkeys(normalize_target_id(value) for value in values))
