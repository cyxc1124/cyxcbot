"""Danmaku failures retain the selected fallback and safe reason only."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from nonebot.log import logger
from test_danmaku_client_reconnect import danmaku_client_module as danmaku_client_module

from utils.bilibili_api import wbi


@pytest.fixture
def module(danmaku_client_module):
    return danmaku_client_module


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert not any("private-marker" in line for line in lines)


def _warnings(logs):
    return [line.record["message"] for line in logs if line.record["level"].no >= 30]


def _auth(module, code):
    data = json.dumps({"code": code, "data": {"token": "private-marker"}})
    return SimpleNamespace(
        type=aiohttp.WSMsgType.BINARY,
        data=module.Frame.encode(module.WS.OP_CONNECT_SUCCESS, data),
    )


@pytest.mark.parametrize("cached", [False, True])
async def test_server_info_failure_matches_actual_connection(
    module, monkeypatch, logs, cached
):
    session = MagicMock()
    client = module.DanmakuClient(session, 123)
    host = module.DEFAULT_DANMU_INFO["host_list"][0]["host"]
    if cached:
        host = "cached.invalid"
        client._danmu_info = {
            "token": "private-marker",
            "host_list": [{"host": host, "wss_port": 443}],
        }
    monkeypatch.setattr(
        module.wbi, "sign_params", AsyncMock(return_value="private-marker")
    )
    response = session.get.return_value.__aenter__.return_value
    response.status = 403
    response.text.return_value = "private-marker"
    socket = AsyncMock()
    socket.receive.return_value = _auth(module, 0)
    session.ws_connect = AsyncMock(return_value=socket)
    await client._update_danmu_info()
    await client._connect()
    await client._cancel_io_tasks()
    assert session.ws_connect.await_args.args[0] == f"wss://{host}:443/sub"
    response.text.assert_not_awaited()
    source = "缓存" if cached else "默认"
    assert _warnings(logs) == [
        f"房间 123 获取弹幕服务器信息失败（HTTP 403），尝试{source}服务器"
    ]


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"code": -352, "message": "private-marker"}, "API code=-352"),
        ({"code": "private-marker"}, "响应无效"),
        ({"code": 0, "data": None}, "服务器信息无效"),
        ({"code": 0, "data": {}}, "弹幕凭据缺失或无效"),
        ({"code": 0, "data": {"token": "  "}}, "弹幕凭据缺失或无效"),
        ({"code": 0, "data": {"token": 1}}, "弹幕凭据缺失或无效"),
        (
            {
                "code": 0,
                "data": {"host_list": [{"host": "new.invalid", "wss_port": 443}]},
            },
            "弹幕凭据缺失或无效",
        ),
        (ValueError("private-marker"), "ValueError"),
    ],
)
async def test_bad_refresh_does_not_replace_cache(
    module, monkeypatch, logs, payload, reason
):
    session = MagicMock()
    client = module.DanmakuClient(session, 123)
    cached = client._danmu_info = {
        "token": "private-marker-old",
        "host_list": [{"host": "cached.invalid", "wss_port": 443}],
    }
    monkeypatch.setattr(module.wbi, "sign_params", AsyncMock(return_value=None))
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.side_effect = [payload]
    await client._update_danmu_info()
    assert client._danmu_info is cached
    assert client._danmu_info["token"] == "private-marker-old"
    assert _warnings(logs) == [
        f"房间 123 获取弹幕服务器信息失败（{reason}），尝试缓存服务器"
    ]


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(
    "server_fields",
    [
        {},
        {"host_list": []},
        {"host_list": "private-marker"},
        {
            "host_list": [
                None,
                {},
                {"host": "incomplete.invalid"},
                {"host": " ", "wss_port": 443},
                {"host": "bad.invalid", "wss_port": True},
                {"host": "bad.invalid", "wss_port": 65536},
                {"host": "bad.invalid", "wss_port": 0},
                {"host": "bad.invalid/private-marker", "wss_port": 443},
            ]
        },
    ],
)
async def test_fresh_token_uses_last_usable_servers(
    module, logs, cached, server_fields
):
    session = MagicMock()
    client = module.DanmakuClient(session, 123)
    host = module.DEFAULT_DANMU_INFO["host_list"][0]["host"]
    if cached:
        host = "cached.invalid"
        client._danmu_info = {
            "token": "private-marker-old",
            "host_list": [{"host": host, "wss_port": 443}],
        }
    data = {"token": "private-marker-new", **server_fields}
    response = SimpleNamespace(
        status=200, json=AsyncMock(return_value={"code": 0, "data": data})
    )
    await client._handle_danmu_info_response(response)
    socket = AsyncMock()
    socket.receive.return_value = _auth(module, 0)
    session.ws_connect = AsyncMock(return_value=socket)
    await client._connect()
    await client._cancel_io_tasks()
    session.ws_connect.assert_awaited_once()
    assert session.ws_connect.await_args.args[0] == f"wss://{host}:443/sub"
    frame = socket.send_bytes.await_args.args[0]
    assert (
        json.loads(frame[module.WS.PACKAGE_HEADER_TOTAL_LENGTH :])["key"]
        == "private-marker-new"
    )
    assert module.DEFAULT_DANMU_INFO["token"] == ""
    source = "缓存" if cached else "默认"
    assert _warnings(logs) == [
        f"房间 123 获取弹幕服务器信息失败（未返回可用服务器），尝试{source}服务器"
    ]


async def test_mixed_server_list_preserves_usable_order(module, logs):
    client = module.DanmakuClient(MagicMock(), 123)
    hosts = [
        {"host": "first.invalid", "wss_port": "443"},
        {"host": "[2001:db8::1]", "wss_port": 2245},
    ]
    data = {"token": "private-marker", "host_list": [None, hosts[0], {}, hosts[1]]}
    response = SimpleNamespace(
        status=200, json=AsyncMock(return_value={"code": 0, "data": data})
    )
    await client._handle_danmu_info_response(response)
    assert client._danmu_info["host_list"] == hosts
    assert not _warnings(logs)


async def test_auth_failure_reports_only_one_safe_reason_after_all_hosts(module, logs):
    session = MagicMock()
    client = module.DanmakuClient(session, 123)
    client._danmu_info = {
        "token": "private-marker",
        "host_list": [{"host": "private-marker", "wss_port": 443}] * 2,
    }
    client._update_danmu_info = AsyncMock()
    socket = AsyncMock()
    socket.receive.return_value = _auth(module, -101)
    session.ws_connect = AsyncMock(side_effect=[OSError("private-marker"), socket])
    try:
        await client.start()
    except ConnectionError:
        logger.opt(exception=True).error("房间 123 弹幕客户端启动失败")
    assert session.ws_connect.await_count == 2
    assert not client._running
    assert len(_warnings(logs)) == 1
    assert "认证失败 code=-101" in logs[-1]


async def test_buvid_exception_is_detached_from_startup_log(module, logs):
    client = module.DanmakuClient(MagicMock(), 123, "SESSDATA=private-marker")
    client._ensure_buvid = AsyncMock(side_effect=TimeoutError("private-marker"))
    try:
        await client.start()
    except ConnectionError:
        logger.opt(exception=True).error("弹幕客户端启动失败")
    assert len(_warnings(logs)) == 1
    assert "TimeoutError" in logs[-1]


async def test_signing_diagnostics_exclude_keys_and_response_text(monkeypatch, logs):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.side_effect = [
        {"code": -1, "message": "private-marker"},
        ValueError("private-marker"),
    ]
    monkeypatch.setattr(wbi, "_wbi_key_cache", "private-marker")
    monkeypatch.setattr(wbi, "_wbi_key_expire", float("inf"))
    assert await wbi.get_wbi_key(session) == "private-marker"
    assert not any("private-" in line for line in logs)
    assert await wbi.get_wbi_key(session, force_refresh=True) is None
    assert await wbi.get_wbi_key(session, force_refresh=True) is None
    assert _warnings(logs) == [
        "获取WBI Key失败: API code=-1",
        "获取WBI Key异常: ValueError",
    ]
