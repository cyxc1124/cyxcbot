"""Non-queue monitors retry ordinary exceptions on their next poll."""

import asyncio
import sys
from time import monotonic
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.qq import Adapter, Bot
from nonebot.drivers import Response
from test_dynamic_monitor_perf import _dynamic, _make_monitor
from test_dynamic_monitor_perf import dynamic_monitor_module as dynamic_monitor_module
from test_push_dispatcher import dispatcher_env as dispatcher_env
from yarl import URL

from shared.adapter import outbound as b
from shared.notify.delivery import PendingDelivery


@pytest.mark.parametrize("case", ["plain", "slow", "contradictory", "empty"])
async def test_legacy_actual_sdk(dynamic_monitor_module, monkeypatch, case):
    async def probe(out):
        calls = []
        begin = monotonic()

        class Local:
            _call_api = Adapter._call_api

            def get_api_base(self):
                return URL("https://qq.invalid/")

            def get_auth_base(self):
                return URL("https://qq.invalid/ready")

            async def request(self, req):
                if req.url.path == "/ready":
                    return Response(
                        200, content=b'{"access_token":"","expires_in":3600}'
                    )
                assert req.url.path.endswith("/groups/OPENID_A/messages")
                calls.append(
                    (
                        round(monotonic() - begin, 3),
                        req.json["content"],
                        req.json["msg_seq"],
                    )
                )
                if len(calls) == 1:
                    if case == "slow":
                        await asyncio.sleep(0.15)
                    if case == "contradictory":
                        return Response(
                            200, content=b'{"id":"accepted-1","code":40034100}'
                        )
                    if case == "empty":
                        return Response(200, content=b"{}")
                return Response(200, content=b'{"id":"accepted"}')

        bot = Bot(Local(), "1", SimpleNamespace(id="1", secret=""))
        monkeypatch.setattr(out, "iter_official_bots", lambda: [bot])
        monkeypatch.setattr(out, "_official_locks", {})
        monkeypatch.setattr(out, "_official_last_sent", {})
        monkeypatch.setattr(out, "_OFFICIAL_STARTED_AT", 0)
        from unittest.mock import AsyncMock

        from shared.push import rate_limiter

        monkeypatch.setattr(
            rate_limiter,
            "get_target_rate_limiter",
            lambda: SimpleNamespace(record_official_reply=AsyncMock()),
        )
        monitor = _make_monitor(dynamic_monitor_module.DynamicMonitor)
        monitor.sender = dynamic_monitor_module.DynamicSender()
        monitor.config.dynamic_monitor_mapping = {"123": ["OPENID_A"]}
        monitor._pending_targets[("123", 201, False)] = PendingDelivery(
            Message("one"), ["OPENID_A"], []
        )

        async def send_group(*args, **kw):
            assert kw["can_send"]() and not hasattr(kw["can_send"], "wait_before_part")
            return await out.send_group(*args, **kw)

        monkeypatch.setattr(
            sys.modules["plugins.dynamic_monitor.sender"], "send_group", send_group
        )
        item = _dynamic(201)
        completed = await monitor._send_dynamic_notification("123", item)

        if not completed:
            await monitor._send_dynamic_notification("123", item)
        return calls

    monkeypatch.setattr(b, "_PUSH_REQUEST_TIMEOUT", 0.05)
    assert len(await probe(b)) == 1
