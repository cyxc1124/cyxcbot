"""An open logs stream must stop forwarding data when its authorization lapses."""

import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nonebot.log import logger
from test_auth_password_change import NEW_PASSWORD, OLD_PASSWORD
from test_auth_password_change import auth_client as auth_client
from test_logs_sse import api as api
from test_logs_sse import app as app
from test_logs_sse import connection, entry, next_body


async def _data(messages):
    async with asyncio.timeout(3):
        while body := await next_body(messages):
            if body.startswith(b"data: "):
                return json.loads(body.removeprefix(b"data: "))["message"]
    return None


async def test_stream_requires_expiration(app):
    from admin.auth.jwt import create_access_token

    application, _, _ = app
    token = create_access_token(
        "admin", {"exp": str(int(time()) + 60)}, password_hash="stored-bcrypt-hash"
    )
    async with (
        asyncio.timeout(3),
        AsyncClient(
            transport=ASGITransport(application), base_url="http://test"
        ) as client,
    ):
        response = await client.get(
            "/api/v1/logs/stream", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 401


async def test_expiry_stops_idle_read_without_waiting_for_a_log(app, api, monkeypatch):
    from admin.auth.jwt import decode_access_token

    logs, hub = api
    application, session, token = app
    expiry = decode_access_token(token)["exp"]
    # The next wake-up must be the token deadline, before the DB recheck.
    monkeypatch.setattr(logs, "time", MagicMock(side_effect=[expiry - 0.02, expiry]))
    async with connection(application, token) as (messages, _, task):
        assert await _data(messages) is None
        await asyncio.wait_for(task, 1)
    assert not hub._subscribers
    assert session.scalar.await_count == 1


async def test_expiry_checked_after_a_read_and_before_yield(app, api, monkeypatch):
    from admin.auth.jwt import decode_access_token

    logs, _ = api
    application, _, token = app
    expiry = decode_access_token(token)["exp"]
    now = expiry - 1
    monkeypatch.setattr(logs, "time", lambda: now)

    advance = asyncio.Event()

    async def replay(_):
        nonlocal now
        yield entry("first").to_dict()
        await advance.wait()
        now = expiry
        yield entry("expired").to_dict()

    monkeypatch.setattr(logs, "_stream_logs", replay)
    async with connection(application, token) as (messages, _, task):
        assert await _data(messages) == "first"
        advance.set()
        assert await _data(messages) is None
        await asyncio.wait_for(task, 1)


@pytest.mark.parametrize(
    "reason", ["deleted", "demoted", "changed", "error", "timeout"]
)
async def test_idle_stream_rechecks_and_fails_closed(app, api, monkeypatch, reason):
    from admin import deps

    logs, hub = api
    application, initial, token = app
    monkeypatch.setattr(logs, "_STREAM_AUTH_INTERVAL", 0.02)
    monkeypatch.setattr(logs, "_STREAM_AUTH_TIMEOUT", 0.05)
    second = MagicMock()
    second.__aenter__.return_value = second
    second.scalar = AsyncMock(
        return_value=None
        if reason == "deleted"
        else SimpleNamespace(
            username="admin",
            is_admin=reason != "demoted",
            password_hash="new-hash" if reason == "changed" else "stored-bcrypt-hash",
        )
    )
    if reason == "error":
        second.scalar.side_effect = RuntimeError("private-auth-details")
    elif reason == "timeout":

        async def blocked(_):
            await asyncio.Event().wait()

        second.scalar.side_effect = blocked
    monkeypatch.setattr(deps, "get_session", MagicMock(side_effect=[initial, second]))
    warnings = []
    sink = logger.add(warnings.append, level="WARNING", diagnose=False)
    try:
        async with connection(application, token) as (messages, _, task):
            assert await _data(messages) is None
            await asyncio.wait_for(task, 1)
    finally:
        logger.remove(sink)
    assert not hub._subscribers
    initial.__aexit__.assert_awaited_once()
    second.__aexit__.assert_awaited_once()
    assert len(warnings) == int(reason in {"error", "timeout"})
    assert "private-auth-details" not in "".join(warnings)
    assert token not in "".join(warnings)


async def test_cookie_stream_rechecks_once_per_interval_not_per_line(
    api, app, monkeypatch
):
    from admin.auth.session import SESSION_COOKIE, SESSION_HEADER

    logs, hub = api
    application, session, token = app
    now = 0
    monkeypatch.setattr(logs, "monotonic", lambda: now)

    async def cookie_app(scope, receive, send):
        scope["headers"] = [
            (b"cookie", f"{SESSION_COOKIE}={token}".encode()),
            (SESSION_HEADER.lower().encode(), b"cookie"),
        ]
        await application(scope, receive, send)

    for index in range(100):
        hub.publish(entry(str(index)))
    async with connection(cookie_app, token) as (messages, _, task):
        for index in range(100):
            assert await _data(messages) == str(index)
        assert session.scalar.await_count == 1
        now += logs._STREAM_AUTH_INTERVAL
        hub.publish(entry("valid"))
        assert await _data(messages) == "valid"
        assert session.scalar.await_count == 2
        session.scalar.return_value.is_admin = False
        now += logs._STREAM_AUTH_INTERVAL
        hub.publish(entry("blocked"))
        assert await _data(messages) is None
        await asyncio.wait_for(task, 1)
    assert not hub._subscribers
    assert session.scalar.await_count == 3


async def test_password_change_revokes_open_stream_and_new_token_can_reconnect(
    api, auth_client, monkeypatch
):
    logs, hub = api
    client, _ = auth_client
    old_token = client.headers["Authorization"].removeprefix("Bearer ")
    application = FastAPI()
    application.include_router(logs.router, prefix="/api/v1")
    now = 0
    monkeypatch.setattr(logs, "monotonic", lambda: now)
    hub.publish(entry("before"))
    async with connection(application, old_token) as (messages, _, task):
        assert await _data(messages) == "before"
        changed = await client.put(
            "auth/password",
            json={"current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD},
        )
        assert changed.status_code == 200
        now += logs._STREAM_AUTH_INTERVAL
        hub.publish(entry("after"))
        assert await _data(messages) is None
        await asyncio.wait_for(task, 1)
    assert not hub._subscribers
    token = changed.json()["access_token"]
    async with connection(application, token) as (messages, _, _):
        assert await _data(messages) == "before"
        assert await _data(messages) == "after"
    assert not hub._subscribers


async def test_valid_idle_recheck_preserves_read_and_disconnect_releases_it(
    api, app, monkeypatch
):
    logs, hub = api
    application, session, token = app
    checked = asyncio.Event()
    first_queue = None

    async def lookup(_):
        nonlocal first_queue
        if hub._subscribers:
            first_queue = next(iter(hub._subscribers))
            monkeypatch.setattr(logs, "_STREAM_AUTH_INTERVAL", 30)
            checked.set()
        return session.scalar.return_value

    session.scalar.side_effect = lookup
    monkeypatch.setattr(logs, "_STREAM_AUTH_INTERVAL", 0.02)
    async with connection(application, token) as (messages, _, _):
        await asyncio.wait_for(checked.wait(), 1)
        hub.publish(entry("still live"))
        assert await _data(messages) == "still live"
        assert list(hub._subscribers) == [first_queue]
        assert session.__aexit__.await_count == 2
    assert not hub._subscribers


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
@pytest.mark.parametrize("reason", ["expired", "demoted"])
async def test_revoke_cancels_stalled_sender_and_discards_prefetch(
    app, api, monkeypatch, spec_version, reason
):
    from admin.auth.jwt import decode_access_token

    logs, hub = api
    application, session, token = app
    expiry = decode_access_token(token)["exp"]
    now = expiry - 60
    monkeypatch.setattr(logs, "time", lambda: now)
    monkeypatch.setattr(logs, "_STREAM_AUTH_INTERVAL", 0.05)
    blocked = asyncio.Event()
    resume = asyncio.Event()
    cancelled = asyncio.Event()

    async def stall(message):
        if message.get("body", b"").startswith(b"data:"):
            blocked.set()
            try:
                await resume.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async with connection(
        application, token, spec_version=spec_version, send_hook=stall
    ) as (messages, _, task):
        try:
            assert await next_body(messages) == b": ping\n\n"
            for index in range(30):
                hub.publish(entry(str(index)))
            await asyncio.wait_for(blocked.wait(), 1)
            assert await _data(messages) == "0"
            await asyncio.sleep(0.01)
            assert hub._subscribers
            if reason == "expired":
                now = expiry
            else:
                session.scalar.return_value.is_admin = False
            hub.publish(entry("revoked"))
            await asyncio.wait_for(cancelled.wait(), 1)
            await asyncio.wait_for(task, 1)
            assert not hub._subscribers
            assert await next_body(messages) == b""
            assert messages.empty()
        finally:
            resume.set()


def test_stream_preserves_openapi_sse_and_authentication(app):
    application, _, _ = app
    endpoint = application.openapi()["paths"]["/api/v1/logs/stream"]["get"]
    assert "text/event-stream" in endpoint["responses"]["200"]["content"]
    assert endpoint["security"] == [{"HTTPBearer": []}]
