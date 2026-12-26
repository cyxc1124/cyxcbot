"""Exercise a stalled native QQ message POST through a local HTTP peer."""

import asyncio
import json
from collections import Counter
from time import monotonic

import httpx
from nonebot.drivers import Response
from nonebot.drivers.httpx import Mixin as HTTPXDriver
from sqlalchemy import select
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api
from test_push_pressure import traffic as traffic
from yarl import URL

from shared.adapter import outbound
from shared.db.models import PushAttempt


async def test_hung_native_qq_is_bounded_and_leaves_onebot_capacity(
    traffic, monkeypatch
):
    monkeypatch.setattr(outbound, "_PUSH_REQUEST_TIMEOUT", 4.0)
    run = traffic.dispatcher
    qq = outbound.iter_official_bots()[0]
    request = qq.adapter.request
    driver = HTTPXDriver()
    active_at_server = set()
    effective_timeouts = []
    full = asyncio.Event()
    all_sockets = set()
    finish_server = asyncio.Event()

    async def endpoint(reader, writer):
        all_sockets.add(writer)
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            line, *fields = raw.decode().splitlines()
            assert line.startswith("POST /v2/groups/") and "/messages " in line
            for field in fields:
                if field.lower().startswith("content-length:"):
                    await reader.readexactly(int(field.split(":", 1)[1]))
            active_at_server.add(line.split(" ")[1])
            if len(active_at_server) == 15:
                full.set()
            await finish_server.wait()
        finally:
            writer.close()
            await writer.wait_closed()
            all_sockets.discard(writer)

    server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    base = URL(f"http://127.0.0.1:{port}/")
    monkeypatch.setattr(qq.adapter, "get_api_base", lambda: base)
    send = httpx.AsyncClient.send

    async def observe(client, req, **kwargs):
        if req.url.port == port:
            effective_timeouts.append(req.extensions["timeout"])
        return await send(client, req, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)

    async def use_local_driver(req):
        if req.url.path == "/ready":
            return Response(
                200, content=b'{"access_token":"local-test","expires_in":3600}'
            )
        if req.url.path.endswith("/messages"):
            return await driver.request(req)
        return await request(req)

    monkeypatch.setattr(qq.adapter, "request", use_local_driver)

    try:
        async with asyncio.timeout(28):
            hung = await traffic.submit("qq", 16)
            await full.wait()
            assert all(set(row.values()) == {4.0} for row in effective_timeouts)
            assert run._network._value == 1 and len(effective_timeouts) == 15
            probe = await traffic.submit("onebot", 1)
            await traffic.wait(probe)
            assert len(probe.receipts) == 1 and run._network._value == 1
            begin_abort = monotonic()
            response = await _api(
                traffic.env, f"batches/{hung.batch_id}/abort", {}, status=202
            )
            elapsed = monotonic() - begin_abort
            assert response["batch"]["execution_phase"] == "stopping"
            assert elapsed < 1
            await asyncio.wait_for(traffic.wait(hung), 8)
            assert run._network._value == 16
            assert all(pool._value == 15 for pool in run._channel_network.values())
            row = await run.store.get_item(hung.item_id)
            assert sum(t.status == "uncertain" for t in row.targets) == 15
            assert all(
                t.owner_batch_id is None and t.in_flight_part is None
                for t in row.targets
            )
            async with run.session() as db:
                counts = Counter(
                    await db.scalars(
                        select(PushAttempt.status).where(
                            PushAttempt.batch_id == hung.batch_id
                        )
                    )
                )
            assert counts == {"unknown": 15}
            assert len(active_at_server) == 15 and not run._active_batches
            print(
                "NATIVE_QQ_TIMEOUT",
                json.dumps(
                    {
                        "timeouts": effective_timeouts[0],
                        "unknown": counts["unknown"],
                        "peer_receipts": len(probe.receipts),
                        "abort_ack_ms": round(elapsed * 1000),
                        "free_slots": run._network._value,
                    }
                ),
            )
    finally:
        finish_server.set()
        async with asyncio.timeout(2):
            while all_sockets:
                await asyncio.sleep(0.001)
        server.close()
        await server.wait_closed()
