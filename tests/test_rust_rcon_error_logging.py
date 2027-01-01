"""WebRCON 认证和 OneBot 回复同时失败也不能暴露连接密码。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from nonebot.adapters.onebot.v11.exception import NetworkError
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules
from yarl import URL

from utils.rust_rcon import client

_MARKER = "synthetic-password-marker"


@pytest.fixture
def binding():
    return SimpleNamespace(
        id=42, alias="example", host="rcon.invalid", port=28016, password=_MARKER
    )


@pytest.fixture
def refused_handshake(monkeypatch):
    async def refuse(url, **kwargs):
        info = aiohttp.RequestInfo(
            URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url)
        )
        raise aiohttp.WSServerHandshakeError(info, (), status=403)

    session = SimpleNamespace(
        ws_connect=AsyncMock(side_effect=refuse), close=AsyncMock()
    )
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: session)
    return session


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lines.append, diagnose=False, backtrace=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(lines)
    assert "ws://rcon.invalid" not in "".join(lines)


async def test_transport_exception_has_no_visible_handshake_cause(
    refused_handshake, binding, logs
):
    with pytest.raises(client.RconAuthError) as caught:
        await client.execute_rcon_command(
            binding.host, binding.port, binding.password, "status"
        )
    logger.opt(exception=caught.value).error("RCON 请求失败")
    assert "RconAuthError" in logs[-1]
    refused_handshake.close.assert_awaited_once()


@pytest.mark.parametrize("failure", ["handshake", "connection", "unexpected"])
async def test_reply_failure_is_independent_of_rcon_failure(
    monkeypatch, refused_handshake, binding, logs, failure
):
    _ensure_real_db_modules()
    import plugins.rust_rcon as plugin

    if failure == "connection":
        refused_handshake.ws_connect.side_effect = aiohttp.ClientError(_MARKER)
    elif failure == "unexpected":
        refused_handshake.ws_connect.side_effect = RuntimeError(_MARKER)
    finish = AsyncMock(side_effect=NetworkError("QQ 不可用"))
    monkeypatch.setattr(plugin.rust_rcon_cmd, "finish", finish)
    with pytest.raises(NetworkError) as caught:
        await plugin._execute_and_reply(
            binding=binding,
            command="status",
            context="group=1",
            user_id="2",
            label="test",
        )
    # 模拟 NoneBot 记录未捕获的回复失败。
    logger.opt(exception=caught.value).error("Matcher 执行失败")
    assert caught.value.__context__ is None
    assert "NetworkError" in logs[-1]
    refused_handshake.ws_connect.assert_awaited_once()
    finish.assert_awaited_once()
    assert _MARKER not in finish.await_args.args[0]
    assert ("认证失败" in finish.await_args.args[0]) == (failure == "handshake")
