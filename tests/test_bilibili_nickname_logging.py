"""Signed and fallback nickname lookups must not echo upstream data."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger

from utils.bilibili_api import DynamicFetcher, wbi

_MARKER = "private-nickname-marker"


@pytest.mark.parametrize("signed", [True, False])
@pytest.mark.parametrize(
    "status,payload,reason",
    [
        (200, {"code": 0, "data": {"name": _MARKER}}, "成功"),
        (200, {"code": 0, "data": {"name": [_MARKER]}}, "缺少昵称"),
        (200, {"code": -352, "message": _MARKER}, "API code=-352"),
        (200, {"code": _MARKER}, "API code=未知"),
        (200, [_MARKER], "API code=未知"),
        (403, None, "HTTP 403"),
        (200, ValueError(_MARKER), "ValueError"),
    ],
)
async def test_nickname_log_only_has_safe_status(
    monkeypatch, signed, status, payload, reason
):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = status
    if isinstance(payload, Exception):
        response.json = AsyncMock(side_effect=payload)
    else:
        response.json = AsyncMock(return_value=payload)
    monkeypatch.setattr(
        wbi, "sign_params", AsyncMock(return_value=f"sig={_MARKER}" if signed else None)
    )
    fetcher = DynamicFetcher(session, cookie=_MARKER)
    logs = []
    sink = logger.add(logs.append, level="DEBUG", diagnose=False)
    try:
        name = await fetcher.resolve_user_name("123")
        if reason == "成功":
            assert name == _MARKER
            assert await fetcher.resolve_user_name("123") == name
        else:
            assert name is None
    finally:
        logger.remove(sink)
    session.get.assert_called_once()
    assert (_MARKER in session.get.call_args.args[0]) is signed
    assert _MARKER not in "".join(logs)
    assert "api.bilibili.com" not in "".join(logs)
    (outcome,) = [line.record for line in logs if "昵称" in line.record["message"]]
    assert "123" in outcome["message"] and reason in outcome["message"]
    assert outcome["level"].name == "DEBUG" and outcome["exception"] is None


async def test_lookup_exception_omits_non_numeric_input(monkeypatch):
    monkeypatch.setattr(
        wbi, "sign_params", AsyncMock(side_effect=RuntimeError(_MARKER))
    )
    logs = []
    sink = logger.add(logs.append, level="DEBUG", diagnose=False)
    try:
        assert await DynamicFetcher(MagicMock()).resolve_user_name(_MARKER) is None
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(logs)
    assert "RuntimeError" in "".join(logs)
