"""An uncertain settings command and its cancellation have one durable decision."""

import asyncio
import secrets

import pytest
from sqlalchemy import select
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api
from test_push_policy import GENERAL, INTERVAL, PUSH, RATE, TIMEOUT, _patch, _read

from admin.auth.jwt import create_access_token
from shared.db.models import PushCommand, User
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

    async def pause(values, *, push_command, **kwargs):
        if push_command.command_id == ORIGINAL["command_id"]:
            entered.set()
            await resume.wait()
        return await save(values, push_command=push_command, **kwargs)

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
@pytest.mark.parametrize("mixed", [False, True])
async def test_settings_and_cancellation_serialize_on_policy_lock(
    api_env, monkeypatch, cancel_first, mixed
):
    env = api_env
    await _patch(env, {TIMEOUT: 90, "dynamic_monitor_interval": 55}, GENERAL)
    body = {**ORIGINAL, "dynamic_monitor_interval": 37} if mixed else ORIGINAL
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
    write = _patch(env, body, GENERAL, status=409 if cancel_first else 200)
    cancel = _api(env, CANCEL, body)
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
    assert "dynamic_monitor_interval" not in receipt
    current = await _read(env, GENERAL)
    assert current[TIMEOUT] == (90 if cancel_first else 0)
    assert current["dynamic_monitor_interval"] == (
        37 if mixed and not cancel_first else 55
    )
    if mixed:
        await _api(env, CANCEL, ORIGINAL, status=409)
        await _patch(env, ORIGINAL, status=409)
        await _patch(env, body, status=422)
        changed = {**body, "dynamic_monitor_interval": 38}
        await _api(env, CANCEL, changed, status=409)
        await _patch(env, changed, GENERAL, status=409)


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
    confirmed = await _patch(
        env, {**restore, "expected": {TIMEOUT: 5}, "command_id": "restore_confirmed"}
    )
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


@pytest.mark.parametrize("mixed", [False, True])
async def test_cancel_requires_original_command_and_is_scoped_to_admin(api_env, mixed):
    env = api_env
    body = (
        {**ORIGINAL, "x_api_bearer": secrets.token_urlsafe(24)} if mixed else ORIGINAL
    )
    await _patch(env, {TIMEOUT: 90})
    await _api(env, CANCEL, body, headers=env["viewer_headers"], status=403)
    await _api(env, CANCEL, {TIMEOUT: 0}, status=422)
    await _api(env, CANCEL, {"command_id": "old"}, status=400)
    await _api(env, CANCEL, {**ORIGINAL, "expected": {RATE: True}}, status=400)
    await _api(env, CANCEL, {**body, "actor": "admin"}, status=422)
    await _patch(env, {**body, "actor": "admin"}, GENERAL, status=422)
    async with env["dispatcher"].session() as db, db.begin():
        password_hash = await db.scalar(
            select(User.password_hash).where(User.username == "admin")
        )
        db.add(User(username="operator", password_hash=password_hash, is_admin=True))
    token = create_access_token("operator", password_hash=password_hash)
    operator = {"Authorization": f"Bearer {token}"}
    other = await _api(env, CANCEL, body, headers=operator)
    assert other["cancelled"] and not other["replayed"]
    assert (await _patch(env, body, GENERAL if mixed else PUSH))["push_applied"]
    receipt = await _api(env, CANCEL, body)
    assert not receipt["cancelled"] and "x_api_bearer" not in receipt
    again = await _api(env, CANCEL, body, headers=operator)
    assert again["cancelled"] and again["replayed"] and not again["push_applied"]
    assert again[TIMEOUT] == 0 and again["push_version"] == 2
    if mixed:
        await _api(env, CANCEL, {**body, "x_api_bearer": ""}, status=409)
        async with env["dispatcher"].session() as db:
            rows = (await db.scalars(select(PushCommand))).all()
            assert len(rows) == 2
            assert all(
                row.result in ({"cancelled": True}, {"version": 2}) for row in rows
            )
            assert all(len(row.request_signature) == 64 for row in rows)


@pytest.mark.parametrize(
    "partial, explicit",
    [
        ({"triggers": ["changed_alias"]}, {"enabled": True}),
        ({"enabled": False}, {"triggers": []}),
    ],
)
async def test_mixed_command_distinguishes_omitted_alias_fields(
    api_env, partial, explicit
):
    env = api_env
    await _patch(
        env,
        {TIMEOUT: 90, "command_aliases": {"status": {"enabled": False}}, "legacy": 1},
        GENERAL,
    )
    body = {**ORIGINAL, "command_aliases": {"status": partial}}
    changed = {**ORIGINAL, "command_aliases": {"status": {**partial, **explicit}}}
    saved = await _patch(env, body, GENERAL)
    alias = saved["command_aliases"]["status"]
    assert not alias["enabled"] and alias["triggers"]
    await _api(env, CANCEL, changed, status=409)
    await _patch(env, changed, GENERAL, status=409)
    replay = await _api(env, CANCEL, {**body, "log_level": None})
    assert replay["replayed"] and not replay["cancelled"]
    assert replay["command_version"] == saved["command_version"]
    updated = await _patch(
        env, {**changed, "command_id": "new", "expected": {TIMEOUT: 0}}, GENERAL
    )
    expected = {**alias, **explicit}
    assert updated["command_aliases"]["status"] == expected
    prior = await _patch(env, body, GENERAL)
    assert prior["replayed"] and prior["command_aliases"]["status"] == expected


@pytest.mark.parametrize("path", [PUSH, GENERAL])
@pytest.mark.parametrize("precondition", ["expected", "expected_version"])
async def test_rejected_command_remains_terminal(api_env, path, precondition):
    env = api_env
    beginning = await _patch(env, {TIMEOUT: 90})
    original = {TIMEOUT: 0, "command_id": "terminal-refusal"}
    original[precondition] = (
        {TIMEOUT: 90} if precondition == "expected" else beginning["push_version"]
    )
    await _patch(env, {TIMEOUT: 5})
    response = await env["client"].patch(
        path, headers=env["admin_headers"], json=original
    )
    assert response.status_code == 409
    assert response.headers["X-Cyxcbot-Error-Code"] == "push_settings_rejected"
    restored = await _patch(env, {TIMEOUT: 90})
    await _patch(env, original, path, status=409)
    current = await _read(env, path)
    assert (
        current["push_version"] == restored["push_version"] and current[TIMEOUT] == 90
    )
