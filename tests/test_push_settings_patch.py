"""Partial general settings writes and replays of mixed push commands."""

import asyncio
import json

import pytest
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api
from test_push_policy import GENERAL, INTERVAL, PUSH, TIMEOUT, _patch, _read
from test_push_settings_cancel import CANCEL

api_env = _api_env


@pytest.mark.parametrize("mixed", [False, True])
async def test_alias_patch_merges_committed_fields_before_reload(
    api_env, monkeypatch, mixed
):
    env = api_env
    cfg = env["cfg"]
    disable = {"command_aliases": {"status": {"enabled": False}}}
    rename = {"command_aliases": {"status": {"triggers": ["new_status"]}}}
    if mixed:
        disable.update({TIMEOUT: 1, "expected": {TIMEOUT: 0}, "command_id": "disable"})
        rename.update({INTERVAL: 4, "expected": {INTERVAL: 15}, "command_id": "rename"})

    entered, resume = asyncio.Event(), asyncio.Event()
    reload = cfg.reload

    async def pause_first_reload():
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await reload()

    monkeypatch.setattr(cfg, "reload", pause_first_reload)
    first = asyncio.create_task(_patch(env, disable, GENERAL))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert cfg.get_snapshot().command_aliases["status"].enabled
        second = await asyncio.wait_for(_patch(env, rename, GENERAL), 3)
    finally:
        resume.set()
        await first

    expected = {"enabled": False, "triggers": ["new_status"]}
    assert json.loads(await cfg.get_setting("command_aliases"))["status"] == expected
    assert second["command_aliases"]["status"] == expected
    assert (await _read(env, GENERAL))["command_aliases"]["status"] == expected
    assert second["push_version"] == (2 if mixed else 0)
    if mixed:
        assert second[TIMEOUT] == 1 and second[INTERVAL] == 4
        assert second["push_applied"] and first.result()["push_applied"]


async def test_alias_replay_uses_original_decision_after_trigger_moved(api_env):
    env = api_env
    push = {TIMEOUT: 66, "command_id": "mixed"}
    aliases = {"status": {"triggers": ["mixed_trigger"]}}
    body = {**push, "command_aliases": aliases}
    saved = await _patch(env, body, GENERAL)
    moved = await _patch(
        env,
        {
            "command_aliases": {
                "status": {"triggers": ["new_status"]},
                "live_status": {"triggers": ["mixed_trigger"]},
            },
        },
        GENERAL,
    )
    replay = await _patch(env, body, GENERAL)
    receipt = await _api(env, CANCEL, body)
    assert replay["replayed"] and replay["push_applied"]
    assert (
        replay["command_version"] == receipt["command_version"] == saved["push_version"]
    )
    assert replay["command_aliases"] == moved["command_aliases"]
    await _patch(env, {**body, TIMEOUT: 65}, GENERAL, status=409)
    await _patch(env, push, PUSH, status=409)
    await _patch(env, {**body, "command_id": "new"}, GENERAL, status=400)
    current = await _read(env, GENERAL)
    assert current["push_version"] == saved["push_version"]
    assert current["command_aliases"] == moved["command_aliases"]


async def test_new_mixed_command_validates_persisted_prefix_and_rolls_back(api_env):
    env = api_env
    cfg = env["cfg"]
    await cfg.set_settings({"command_extra_prefixes": '["~"]'})
    assert "~" not in cfg.get_snapshot().command_extra_prefixes
    # Setting the prefix materializes the command guard on a fresh DB.
    previous = await cfg.get_setting("command_aliases")
    assert json.loads(previous) == {}
    push = {TIMEOUT: 5, "command_id": "prefix"}
    await _patch(
        env,
        {**push, "command_aliases": {"live_status": {"triggers": ["~status"]}}},
        GENERAL,
        status=400,
    )
    assert await cfg.get_setting("command_aliases") == previous
    assert (await _read(env))["push_version"] == 0
    await _patch(env, push, PUSH, status=409)
    saved = await _patch(env, {**push, "command_id": "revised"}, PUSH)
    assert not saved["replayed"] and saved["command_version"] == 1


async def test_mixed_replay_does_not_require_deleted_proxy(api_env):
    env = api_env
    cfg = env["cfg"]
    proxy = await cfg.upsert_proxy(
        None, {"name": "test", "scheme": "http", "host": "127.0.0.1", "port": 7890}
    )
    body = {TIMEOUT: 30, "command_id": "proxy", "x_proxy_id": proxy}
    saved = await _patch(env, body, GENERAL)
    await _patch(env, {"x_proxy_id": ""}, GENERAL)
    await cfg.remove_proxy(proxy)
    replay = await _patch(env, body, GENERAL)
    assert replay["replayed"] and replay["command_version"] == saved["push_version"]
    assert not cfg.get_snapshot().x_proxy_id
    await _patch(env, {**body, "command_id": "new"}, GENERAL, status=400)
