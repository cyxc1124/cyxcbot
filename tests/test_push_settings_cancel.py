"""An uncertain settings command and its cancellation have one durable decision."""

import asyncio

import pytest
from sqlalchemy import select
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api
from test_push_policy import GENERAL, INTERVAL, PUSH, RATE, TIMEOUT, _patch, _read

from admin.auth.jwt import create_access_token
from shared.db.models import User
from shared.push import policy

api_env = _api_env
CANCEL = "settings/commands/cancel"
ORIGINAL = {TIMEOUT: 0, "expected": {TIMEOUT: 90}, "command_id": "old"}


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_cancel_before_delayed_write_survives_lost_response(
    api_env, monkeypatch, path
):
    env = api_env
    cfg = env["cfg"]
    await _patch(env, {TIMEOUT: 90, INTERVAL: 2})
    entered, resume = asyncio.Event(), asyncio.Event()
    save = cfg.set_settings_with_proxy_check

    async def pause(values, *, push_command):
        if push_command.command_id == ORIGINAL["command_id"]:
            entered.set()
            await resume.wait()
        return await save(values, push_command=push_command)

    async def lose_response():
        raise RuntimeError("lost response after cancellation committed")

    monkeypatch.setattr(cfg, "set_settings_with_proxy_check", pause)
    late = asyncio.create_task(_patch(env, ORIGINAL, path, status=409))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with monkeypatch.context() as mp:
            mp.setattr(cfg, "read_push_policy", lose_response)
            with pytest.raises(RuntimeError, match="lost response"):
                await _api(env, CANCEL, ORIGINAL)
        retry = await _api(env, CANCEL, ORIGINAL)
        assert retry["cancelled"] and retry["replayed"] and not retry["push_applied"]
        assert retry["command_id"] == "old" and retry["command_version"] is None
        assert retry["push_version"] == 1 and retry[TIMEOUT] == 90
        await _patch(env, {INTERVAL: 8, "expected": {INTERVAL: 2}, "command_id": "new"})
    finally:
        resume.set()
        await late

    await _patch(env, ORIGINAL, GENERAL, status=409)
    await _api(env, CANCEL, {**ORIGINAL, TIMEOUT: 1}, status=409)
    await _patch(env, {**ORIGINAL, TIMEOUT: 1}, status=409)
    current = await _api(env, CANCEL, ORIGINAL)
    assert current["cancelled"] and current["push_synced"]
    assert current[TIMEOUT] == 90 and current[INTERVAL] == 8
    assert current["push_version"] == 2


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_settings_and_cancellation_serialize_on_policy_lock(
    api_env, monkeypatch, cancel_first
):
    env = api_env
    await _patch(env, {TIMEOUT: 90})
    first_locked, waiting, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read = policy.read_policy

    async def pause(session, *, lock=False):
        if lock and first_locked.is_set():
            waiting.set()
        current = await read(session, lock=lock)
        if lock and not first_locked.is_set():
            first_locked.set()
            await resume.wait()
        return current

    monkeypatch.setattr(policy, "read_policy", pause)
    write = _patch(env, ORIGINAL, GENERAL, status=409 if cancel_first else 200)
    cancel = _api(env, CANCEL, ORIGINAL)
    first, second = (cancel, write) if cancel_first else (write, cancel)
    task = asyncio.create_task(first)
    try:
        await asyncio.wait_for(first_locked.wait(), 3)
        other = asyncio.create_task(second)
        await asyncio.wait_for(waiting.wait(), 3)
        assert not other.done()
    finally:
        resume.set()
    results = await asyncio.gather(task, other)
    receipt = results[0 if cancel_first else 1]
    assert receipt["cancelled"] is cancel_first
    assert receipt["command_version"] == (None if cancel_first else 2)
    assert (await _read(env))[TIMEOUT] == (90 if cancel_first else 0)


async def test_cancel_committed_command_never_restores_old_values(api_env):
    env = api_env
    await _patch(env, {TIMEOUT: 90})
    await _patch(env, ORIGINAL)
    await _patch(env, {RATE: True}, GENERAL)
    prior = await _api(env, CANCEL, ORIGINAL)
    assert prior["replayed"] and not prior["cancelled"] and prior["push_applied"]
    assert prior["command_version"] == 2 and prior["push_version"] == 3
    assert prior[RATE] and prior[TIMEOUT] == 0
    await _api(env, CANCEL, {**ORIGINAL, "expected": {TIMEOUT: 5}}, status=409)
    await _patch(env, {TIMEOUT: 5}, GENERAL)
    again = await _api(env, CANCEL, ORIGINAL)
    assert not again["cancelled"] and not again["push_applied"]
    assert again["command_version"] == 2 and again[TIMEOUT] == 5
    replay = await _patch(env, ORIGINAL)
    assert replay["replayed"] and not replay["push_applied"]
    restore = {TIMEOUT: 90, "expected": {TIMEOUT: 0}, "command_id": "restore"}
    await _patch(env, restore, status=409)
    assert (await _read(env))["push_version"] == 4
    confirmed = await _patch(env, {**restore, "expected": {TIMEOUT: 5}})
    assert confirmed[TIMEOUT] == 90 and confirmed[RATE]


async def test_cancel_after_conflict_still_blocks_late_write_when_value_returns(
    api_env,
):
    env = api_env
    await _patch(env, {TIMEOUT: 5})
    await _patch(env, ORIGINAL, status=409)
    receipt = await _api(env, CANCEL, ORIGINAL)
    assert receipt["cancelled"] and receipt[TIMEOUT] == 5
    restored = await _patch(env, {TIMEOUT: 90}, GENERAL)
    await _patch(env, ORIGINAL, status=409)
    assert (await _read(env))["push_version"] == restored["push_version"]


async def test_cancel_does_not_activate_an_unsynced_write(api_env, monkeypatch):
    env = api_env
    await _patch(env, {TIMEOUT: 90})

    async def fail():
        raise RuntimeError("failed reload")

    with monkeypatch.context() as mp:
        mp.setattr(env["cfg"], "load", fail)
        await _patch(env, ORIGINAL, status=503)
    receipt = await _api(env, CANCEL, ORIGINAL)
    assert not receipt["cancelled"] and not receipt["push_applied"]
    assert receipt["command_version"] == receipt["push_version"] == 2
    assert receipt[TIMEOUT] == 0 and receipt["push_effective"][TIMEOUT] == 90
    assert not receipt["push_synced"]
    assert (await _patch(env, ORIGINAL))["push_applied"]


async def test_cancel_requires_original_command_and_is_scoped_to_admin(api_env):
    env = api_env
    await _patch(env, {TIMEOUT: 90})
    await _api(env, CANCEL, ORIGINAL, headers=env["viewer_headers"], status=403)
    await _api(env, CANCEL, {TIMEOUT: 0}, status=422)
    await _api(env, CANCEL, {"command_id": "old"}, status=400)
    await _api(env, CANCEL, {**ORIGINAL, "expected": {RATE: True}}, status=400)
    await _api(env, CANCEL, {**ORIGINAL, "actor": "admin"}, status=422)
    async with env["dispatcher"].session() as db, db.begin():
        password_hash = await db.scalar(
            select(User.password_hash).where(User.username == "admin")
        )
        db.add(User(username="operator", password_hash=password_hash, is_admin=True))
    token = create_access_token("operator", password_hash=password_hash)
    operator = {"Authorization": f"Bearer {token}"}
    other = await _api(env, CANCEL, ORIGINAL, headers=operator)
    assert other["cancelled"] and not other["replayed"]
    assert (await _patch(env, ORIGINAL))["push_applied"]
    assert not (await _api(env, CANCEL, ORIGINAL))["cancelled"]
    again = await _api(env, CANCEL, ORIGINAL, headers=operator)
    assert again["cancelled"] and again["replayed"] and not again["push_applied"]
    assert again[TIMEOUT] == 0 and again["push_version"] == 2
