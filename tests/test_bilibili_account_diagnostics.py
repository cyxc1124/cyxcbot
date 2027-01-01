"""Exercise the actual nav response and account selection logic with fake HTTP."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules


@pytest.fixture
def probe(monkeypatch):
    _ensure_real_db_modules()
    from admin.services import connection_status as service

    session = MagicMock()
    session.__aenter__.return_value = session
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    monkeypatch.setattr(service.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(service, "_bilibili_status_probe", None)
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield service, session, response, lines
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(lines)
    assert all(line.record["exception"] is None for line in lines)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        {"code": False, "data": {"isLogin": False}},
        {"code": "private-code"},
        {"code": 0},
        {"code": 0, "data": []},
        {"code": 0, "data": {"isLogin": "false"}},
        {"code": 0, "data": {"isLogin": True, "uname": {}}},
        {"code": 0, "data": {"isLogin": True, "mid": "private-invalid"}},
    ],
)
async def test_bad_nav_response_does_not_expire_login(probe, payload):
    service, _, response, lines = probe
    response.json.return_value = payload
    result = await service.check_bilibili_cookie("private-cookie")
    assert result["status"] == "verify_failed" and result["configured"]
    assert not result["logged_in"] and result["uid"] is None
    (warning,) = lines
    assert warning.record["level"].name == "WARNING"
    assert "响应格式异常" in warning


async def test_only_definitive_negative_responses_report_expiry(probe):
    service, _, response, lines = probe
    response.json.side_effect = [
        {"code": -101},
        {"code": 0, "data": {"isLogin": False}},
    ]
    result = await service._probe_bilibili_accounts(("private-a", "private-b"))
    assert result["status"] == "session_expired" and not result["logged_in"]
    assert response.json.await_count == 2
    assert not lines


async def test_cached_dashboard_round_reports_twenty_failures_once(probe, monkeypatch):
    service, session, response, lines = probe
    cookies = tuple(f"private-{i}" for i in range(20))
    monkeypatch.setattr(service, "_bilibili_cookies", lambda: cookies)
    response.status = 503
    for _ in range(2):
        result = await service._dashboard_bilibili_status()
        assert result["status"] == "verify_failed"
    assert session.get.call_count == 20
    (warning,) = lines
    assert warning.record["level"].name == "WARNING"
    assert "20 个验证失败" in warning and "HTTP 503 × 20" in warning


@pytest.mark.parametrize("healthy", [False, True])
async def test_mixed_failures_prefer_healthy_then_inconclusive(
    probe, monkeypatch, healthy
):
    service, _, response, lines = probe
    monkeypatch.setattr(service, "_bilibili_cookies", lambda: ("a", "b", "c", "d", "e"))
    expired = {"code": -101}
    valid = {"code": 0, "data": {"isLogin": True, "uname": "demo", "mid": 42}}
    response.json.side_effect = [
        expired,
        {"code": -352, "message": "private-platform", "data": {"isLogin": False}},
        TimeoutError("private-network"),
        valid if healthy else expired,
        expired,
    ]
    result = await service.get_bilibili_connection_status()
    assert result["status"] == ("logged_in" if healthy else "verify_failed")
    assert result["uid"] == ("42" if healthy else None)
    assert response.json.await_count == (4 if healthy else 5)
    (warning,) = lines
    assert "2 个验证失败" in warning
    assert "平台码 -352 × 1" in warning and "TimeoutError × 1" in warning


async def test_cancelled_round_does_not_capture_later_manual_failure(
    probe, monkeypatch
):
    from admin.api.v1 import bilibili

    service, _, response, lines = probe
    response.json.side_effect = [
        asyncio.CancelledError,
        ValueError("private-response"),
    ]
    with pytest.raises(asyncio.CancelledError):
        await service._probe_bilibili_accounts(("private-cookie",))
    assert not lines
    snapshot = SimpleNamespace(
        bilibili_accounts_unreadable=False,
        bilibili_accounts=[SimpleNamespace(uid="100", cookie="private-cookie")],
    )
    monkeypatch.setattr(
        bilibili,
        "get_config_service",
        lambda: SimpleNamespace(get_snapshot=lambda: snapshot),
    )
    result = await bilibili.test_bilibili_account("100", None)
    assert result["status"] == "verify_failed"
    (warning,) = lines
    assert "ValueError" in warning
