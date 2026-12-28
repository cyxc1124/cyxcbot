"""Operator intent, durable cancellation and policy projections through ASGI."""

import asyncio

import pytest
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api
from test_push_policy import GENERAL, INTERVAL, PUSH, RATE, TIMEOUT, _patch, _read


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_delayed_policy_snapshot_never_combines_versions(
    api_env, monkeypatch, path
):
    cfg = api_env["cfg"]
    await _patch(api_env, {INTERVAL: 1})
    original = cfg.read_push_policy
    read_started, selected, release, reply = (asyncio.Event() for _ in range(4))

    async def delayed():
        if read_started.is_set():
            return await original()
        read_started.set()
        await release.wait()
        snapshot = await original()
        selected.set()
        await reply.wait()
        return snapshot

    async def offline():
        raise RuntimeError("reload failed")

    monkeypatch.setattr(cfg, "read_push_policy", delayed)
    request = asyncio.create_task(_read(api_env, path))
    try:
        async with asyncio.timeout(8):
            await read_started.wait()
            with monkeypatch.context() as patch:
                patch.setattr(cfg, "load", offline)
                await _patch(api_env, {INTERVAL: 12}, status=503)
                await _patch(api_env, {INTERVAL: 2}, status=503)
            release.set()
            await selected.wait()
            assert (await _read(api_env))["release_interval_seconds"] == 12
            await _patch(api_env, {INTERVAL: 8})
    finally:
        release.set()
        reply.set()
    result = await request
    assert result["release_interval_seconds"] == result[INTERVAL] == 8
    assert result["push_version"] == result["push_effective_version"] == 4


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_cancel_before_late_write_is_terminal(api_env, monkeypatch, path):
    cfg = api_env["cfg"]
    original = cfg.set_settings
    pause, resume = asyncio.Event(), asyncio.Event()
    body = {INTERVAL: 4, "expected": {INTERVAL: 15}, "command_id": "late"}

    async def delayed(values, *, push_command):
        if not push_command.cancel and not pause.is_set():
            pause.set()
            await resume.wait()
        return await original(values, push_command=push_command)

    monkeypatch.setattr(cfg, "set_settings", delayed)
    task = asyncio.create_task(_patch(api_env, body, path, status=409))
    try:
        await asyncio.wait_for(pause.wait(), 4)
        cancel = await _api(api_env, "settings/commands/cancel", body)
        assert cancel["cancelled"] and not cancel["replayed"]
        assert (await _api(api_env, "settings/commands/cancel", body))["replayed"]
    finally:
        resume.set()
        await task
    await _patch(api_env, body, status=409)
    await _patch(api_env, {**body, INTERVAL: 9}, status=409)
    assert (await _read(api_env))["push_version"] == 0


async def test_committed_and_refused_commands_do_not_reapply_after_reversal(api_env):
    one = {INTERVAL: 7, "expected": {INTERVAL: 15}, "command_id": "prior"}
    refused = {**one, "command_id": "rejected"}
    assert (await _patch(api_env, one))["command_version"] == 1
    await _patch(api_env, refused, status=409)
    await _patch(api_env, {INTERVAL: 15})
    await _patch(api_env, refused, status=409)
    replay = await _patch(api_env, one, GENERAL)
    assert replay["replayed"] and not replay["push_applied"]
    result = await _api(api_env, "settings/commands/cancel", one)
    assert not result["cancelled"] and result["command_version"] == 1
    assert result["push_version"] == 2 and result[INTERVAL] == 15


async def test_stale_admin_and_mixed_policy_never_write(api_env):
    headers = {**api_env["admin_headers"], "X-Cyxcbot-Expected-Admin": "another"}
    response = await api_env["client"].patch(PUSH, headers=headers, json={RATE: True})
    assert (
        response.status_code == 409
        and response.headers["X-Cyxcbot-Admin-Changed"] == "1"
    )
    await _patch(api_env, {RATE: True, "log_level": "DEBUG"}, GENERAL, status=422)
    assert (await _read(api_env))["push_version"] == 0


async def test_strict_limits_are_visible_until_callback_completes(api_env, monkeypatch):
    cfg = api_env["cfg"]
    await _patch(api_env, {INTERVAL: 1, RATE: False, TIMEOUT: 0})

    async def fail():
        raise RuntimeError("reload unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(cfg, "load", fail)
        await _patch(api_env, {INTERVAL: 12, RATE: True, TIMEOUT: 20}, status=503)
        await _patch(api_env, {INTERVAL: 3, RATE: False, TIMEOUT: 0}, status=503)
    for path in (PUSH, GENERAL):
        state = await _read(api_env, path)
        assert not state["push_synced"] and state["push_effective"][INTERVAL] == 1
        assert state[INTERVAL] == 3
        assert state["release_interval_seconds"] == state["auto_interval_seconds"] == 12
        assert state["online_timeout_minutes"] == 20
    await cfg.reload()
    current = await _read(api_env)
    assert current["push_synced"] and current["release_interval_seconds"] == 3
    assert current["auto_interval_seconds"] == current["online_timeout_minutes"] == 0
