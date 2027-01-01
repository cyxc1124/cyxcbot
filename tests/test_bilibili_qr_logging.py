"""Bilibili QR failures return only a reference and stable user guidance."""

import asyncio
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from admin.api.v1 import bilibili as api  # noqa: E402
from admin.schemas.bilibili import QrcodePollRequest  # noqa: E402
from shared.bilibili import qrcode_login as qr  # noqa: E402


@pytest.fixture
def probe(monkeypatch):
    session = MagicMock()
    session.__aenter__.return_value = session
    response = session.post.return_value.__aenter__.return_value
    monkeypatch.setattr(qr.aiohttp, "ClientSession", MagicMock(return_value=session))
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield (
            response,
            lines,
            QrcodePollRequest(qrcode={"data": {"auth_code": "private-auth"}}),
        )
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(lines)


@pytest.mark.parametrize("poll", [True, False])
@pytest.mark.parametrize("code", [-101, "private-code", 1000000000000, None])
async def test_failed_platform_response_has_one_safe_diagnostic(probe, poll, code):
    response, lines, request = probe
    response.json.return_value = {"code": code, "message": "private-message 超时"}
    with pytest.raises(HTTPException) as result:
        if poll:
            await api.poll_qrcode_login(request, None)
        else:
            await api.start_qrcode_login(None)
    error = result.value
    assert error.status_code == (400 if poll else 502)
    assert "private-" not in error.detail
    reference = re.search(r"错误编号 ([a-f0-9]{12})", error.detail)[1]
    (warning,) = lines
    assert warning.record["level"].name == "WARNING"
    assert warning.record["exception"] is None
    assert reference in warning
    assert ("轮询登录状态" if poll else "获取二维码") in warning
    assert ("平台码=-101" if code == -101 else "平台码=未知") in warning


async def test_poll_network_error_and_cancellation(probe):
    response, lines, request = probe
    response.json.side_effect = TimeoutError("private-network")
    with pytest.raises(HTTPException) as result:
        await api.poll_qrcode_login(request, None)
    assert result.value.status_code == 502 and "private-" not in result.value.detail
    assert len(lines) == 1 and "TimeoutError" in lines[0]
    response.json.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await api.poll_qrcode_login(request, None)
    assert len(lines) == 1


async def test_poll_wait_and_expiry_are_not_faults(probe, monkeypatch):
    response, lines, request = probe
    monkeypatch.setattr(qr.asyncio, "sleep", AsyncMock())
    response.json.side_effect = [
        {"code": 86039},
        {"code": 86038, "message": "private-expired"},
    ]
    with pytest.raises(HTTPException) as result:
        await api.poll_qrcode_login(request, None)
    assert result.value.status_code == 408 and "private-" not in result.value.detail
    assert response.json.await_count == 2
    with pytest.raises(qr.BilibiliQrcodeExpired):
        await qr.poll_tv_qrcode_login(request.qrcode, timeout_seconds=0)
    assert not lines
