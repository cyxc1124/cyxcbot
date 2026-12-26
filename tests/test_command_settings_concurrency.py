"""General settings and RCON edits share one persisted command namespace."""

import asyncio
import secrets

import pytest
from sqlalchemy import select, text
from test_push_admin_api import api_env as _api_env
from test_push_policy import GENERAL, TIMEOUT, _patch, _read

from admin.api.v1 import rust_rcon, rust_rcon_custom
from shared.config import service
from shared.db.models import SystemSetting

api_env = _api_env
BINDINGS = "/api/v1/rust-rcon/bindings"
CUSTOM = "/api/v1/rust-rcon/custom-commands"
ALIAS = {"command_aliases": {"status": {"enabled": True, "triggers": ["qtrial"]}}}
MIXED = {**ALIAS, TIMEOUT: 33, "command_id": "save-alias"}


@pytest.fixture
async def commands(api_env, monkeypatch):
    for module in (rust_rcon, rust_rcon_custom):
        monkeypatch.setattr(module, "get_session", api_env["dispatcher"].session)
    monkeypatch.setattr(rust_rcon, "encrypt_value", lambda _: "")
    # Isolate one trigger. Fuzzy built-ins can also match arguments after an alias.
    aliases = api_env["cfg"].get_snapshot().command_aliases
    await _patch(
        api_env,
        {"command_aliases": {key: {"enabled": False} for key in aliases}},
        GENERAL,
    )
    return api_env


def _binding(env, name="qtrial"):
    return env["client"].post(
        BINDINGS,
        headers=env["admin_headers"],
        json={
            "alias": name,
            "host": "localhost",
            "password": secrets.token_urlsafe(16),
            "allowed_qq_ids": ["10001"],
        },
    )


@pytest.mark.parametrize("rcon_first", [False, True])
@pytest.mark.parametrize("pause", ["transaction", "reload"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_alias_writes_serialize_before_commit_and_ignore_stale_reload(
    commands, monkeypatch, rcon_first, pause, mixed
):
    env = commands
    cfg = env["cfg"]
    entered, resume, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    method = "load" if pause == "reload" else "read_command_settings"
    original = getattr(cfg, method)
    lock = service.lock_setting

    async def observe_lock(*args):
        if entered.is_set():
            waiting.set()
        await lock(*args)

    async def delayed(*args):
        if pause == "reload":
            entered.set()
            await resume.wait()
        result = await original(*args)
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return result

    monkeypatch.setattr(service, "lock_setting", observe_lock)
    monkeypatch.setattr(cfg, method, delayed)

    async def general():
        await _patch(
            env, MIXED if mixed else ALIAS, GENERAL, status=400 if rcon_first else 200
        )

    async def rcon():
        response = await _binding(env)
        assert response.status_code == (201 if rcon_first else 400)

    first, second = (rcon, general) if rcon_first else (general, rcon)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(first())
        try:
            await entered.wait()
            other = tasks.create_task(second())
            if pause == "transaction":
                await waiting.wait()
                assert not other.done()
            else:
                await other  # A slow reload must not hold the database lock.
        finally:
            resume.set()

    snapshot = cfg.get_snapshot()
    assert [row.alias for row in snapshot.rust_rcon_bindings] == (
        ["qtrial"] if rcon_first else []
    )
    assert ("qtrial" in snapshot.command_aliases["status"].triggers) is not rcon_first
    assert (await _read(env))["push_version"] == int(mixed and not rcon_first)


async def test_failed_reload_preserves_mixed_decision_and_allows_reuse(
    commands, monkeypatch
):
    env = commands
    cfg = env["cfg"]

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, MIXED, GENERAL, status=503)
        assert (await _binding(env)).status_code == 400
    assert (await _patch(env, MIXED, GENERAL))["replayed"]
    await _patch(env, {"command_aliases": {"status": {"enabled": False}}}, GENERAL)
    created = await _binding(env)
    assert created.status_code == 201
    binding = BINDINGS + "/" + str(created.json()["id"])
    assert (await _binding(env)).status_code == 409
    await _patch(env, {"name": "renamed", "allowed_qq_ids": ["10002"]}, binding)
    replay = await _patch(env, MIXED, GENERAL)
    assert (
        replay["replayed"] and replay["command_version"] == replay["push_version"] == 1
    )
    assert not replay["command_aliases"]["status"]["enabled"]
    assert (
        await env["client"].delete(binding, headers=env["admin_headers"])
    ).status_code == 204
    await _patch(env, ALIAS, GENERAL)


async def test_failed_rcon_reload_still_blocks_settings_and_uses_saved_prefixes(
    commands, monkeypatch
):
    env = commands
    cfg = env["cfg"]
    parent = await _binding(env, "server")
    assert parent.status_code == 201
    body = {
        "binding_id": parent.json()["id"],
        "name": "qtrial",
        "template": "status",
        "allowed_qq_ids": ["10001"],
    }

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        with pytest.raises(RuntimeError, match="reload failed"):
            await env["client"].post(CUSTOM, headers=env["admin_headers"], json=body)
        request = {
            **MIXED,
            "command_aliases": {"live_status": ALIAS["command_aliases"]["status"]},
        }
        conflict = await env["client"].patch(
            GENERAL, headers=env["admin_headers"], json=request
        )
        assert conflict.status_code == 400 and "自定义指令" in conflict.json()["detail"]
        assert (await _read(env))["push_version"] == 0
        await _patch(env, {"command_extra_prefixes": ["~"]}, GENERAL, status=503)
        assert (await _binding(env, "~qtrial")).status_code == 409
        response = await env["client"].post(
            CUSTOM, headers=env["admin_headers"], json={**body, "name": "~server"}
        )
        assert response.status_code == 409
    await cfg.reload()
    (custom,) = cfg.get_snapshot().rust_rcon_custom_commands
    assert custom.name == "qtrial"
    custom_url = f"{CUSTOM}/{custom.id}"
    await _patch(env, {"enabled": False}, custom_url)
    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, request, GENERAL, status=400)
        request = {**request, "command_id": "after-disabling-custom-command"}
        await _patch(env, request, GENERAL, status=503)
        await _patch(env, {"enabled": True}, custom_url, status=409)
        await _patch(
            env, {"alias": "qtrial"}, f"{BINDINGS}/{parent.json()['id']}", status=400
        )
    receipt = await _patch(env, request, GENERAL)
    assert receipt["replayed"] and receipt["command_version"] == 1


async def test_new_prefix_cannot_redirect_binding_to_custom_command(commands):
    env = commands
    left, right = await _binding(env, "~server"), await _binding(env, "other")
    assert left.status_code == right.status_code == 201
    command = await env["client"].post(
        CUSTOM,
        headers=env["admin_headers"],
        json={
            "name": "server",
            "binding_id": right.json()["id"],
            "template": "status",
            "allowed_qq_ids": ["10001"],
        },
    )
    assert command.status_code == 201
    await _patch(
        env,
        {"command_extra_prefixes": ["~"], TIMEOUT: 10, "command_id": "mixed-prefix"},
        GENERAL,
        status=400,
    )
    row = await _read(env, GENERAL)
    assert "~" not in row["command_extra_prefixes"] and row["push_version"] == 0
    allowed = await _patch(env, {"command_extra_prefixes": ["^"]}, GENERAL)
    assert allowed["command_extra_prefixes"] == ["^"]


async def test_loading_default_commands_does_not_create_the_writer_guard(api_env):
    cfg = api_env["cfg"]
    assert cfg.get_snapshot().command_aliases["live_status"].enabled
    async with api_env["dispatcher"].session() as db:
        assert (
            await db.scalar(
                select(SystemSetting).where(SystemSetting.key == "command_aliases")
            )
            is None
        )


@pytest.mark.parametrize("stage", ["command_routes", "other_settings"])
async def test_reload_keeps_aliases_and_rcon_routes_in_one_snapshot(
    commands, monkeypatch, stage
):
    env = commands
    cfg = env["cfg"]
    if stage == "command_routes":
        async with env["dispatcher"].session() as db:
            if db.get_bind().dialect.name == "sqlite":
                # Allow the concurrent writer to commit while the reader
                # still holds the earlier settings snapshot.
                assert await db.scalar(text("PRAGMA journal_mode=WAL")) == "wal"
    binding = await _binding(env, "server")
    assert binding.status_code == 201
    await _patch(
        env,
        {"command_aliases": {"live_status": {"enabled": True, "triggers": ["watch"]}}},
        GENERAL,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    queued = asyncio.Queue()
    method = (
        "_load_rust_rcon_bindings"
        if stage == "command_routes"
        else "_load_dynamic_target_data"
    )
    original = getattr(cfg, method)
    reload = cfg.reload
    observed = []

    async def pause_reader(db):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(db)

    async def track_reload():
        queued.put_nowait(None)
        return await reload()

    async def observe(snapshot):
        assert cfg.get_snapshot() is snapshot
        observed.append(
            (
                snapshot.command_aliases["live_status"].enabled,
                [row.name for row in snapshot.rust_rcon_custom_commands],
            )
        )

    cfg.register_reload_callback(observe)
    monkeypatch.setattr(cfg, method, pause_reader)
    monkeypatch.setattr(cfg, "reload", track_reload)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(cfg.reload())
        try:
            await queued.get()
            await entered.wait()
            tasks.create_task(
                _patch(
                    env,
                    {"command_aliases": {"live_status": {"enabled": False}}},
                    GENERAL,
                )
            )
            await queued.get()
            create = tasks.create_task(
                env["client"].post(
                    CUSTOM,
                    headers=env["admin_headers"],
                    json={
                        "name": "watch",
                        "binding_id": binding.json()["id"],
                        "template": "status",
                        "allowed_qq_ids": ["10001"],
                    },
                )
            )
            await queued.get()
        finally:
            release.set()
    assert create.result().status_code == 201
    assert observed == [(True, []), (False, ["watch"])]


@pytest.mark.parametrize("alias", ["status", "ai_image_detect", "rust_player_bind"])
async def test_general_settings_reads_saved_and_effective_commands_after_reload_failure(
    commands, monkeypatch, alias
):
    env = commands

    async def fail():
        raise RuntimeError("test reload failure")

    with monkeypatch.context() as mp:
        mp.setattr(env["cfg"], "load", fail)
        await _patch(
            env, {"command_aliases": {alias: {"enabled": True}}}, GENERAL, status=503
        )
        row = await _read(env, GENERAL)
        assert row["command_saved"]["command_aliases"][alias]["enabled"]
        assert not row["command_aliases"][alias]["enabled"]
    recovered = await _patch(
        env, {"command_aliases": {alias: {"enabled": False}}}, GENERAL
    )
    assert not recovered["command_saved"]["command_aliases"][alias]["enabled"]
    assert not recovered["command_aliases"][alias]["enabled"]


@pytest.mark.parametrize("kind", ["binding", "custom"])
async def test_longer_prefix_cannot_redirect_an_existing_rcon_route(commands, kind):
    env = commands
    await _patch(env, {"command_extra_prefixes": ["!"]}, GENERAL)
    for index, name in enumerate(("~fixture", "fixture")):
        parent = await _binding(env, name if kind == "binding" else f"parent{index}")
        assert parent.status_code == 201
        if kind == "custom":
            response = await env["client"].post(
                CUSTOM,
                headers=env["admin_headers"],
                json={
                    "binding_id": parent.json()["id"],
                    "name": name,
                    "template": "status",
                    "allowed_qq_ids": ["10001"],
                },
            )
            assert response.status_code == 201
    await _patch(env, {"command_extra_prefixes": ["!", "!~"]}, GENERAL, status=400)
    row = await _patch(env, {"command_extra_prefixes": ["!", "^"]}, GENERAL)
    assert set(row["command_extra_prefixes"]) == {"!", "^"}


async def test_reload_saved_command_settings_without_patching(commands, monkeypatch):
    env = commands

    async def failure():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as patcher:
        patcher.setattr(env["cfg"], "load", failure)
        await _patch(env, ALIAS, GENERAL, status=503)
    saved = await _read(env, GENERAL)
    assert saved["command_saved"]["command_aliases"]["status"]["enabled"]
    assert not saved["command_aliases"]["status"]["enabled"]
    endpoint = f"{GENERAL}/commands/reload"
    assert (
        await env["client"].post(endpoint, headers=env["viewer_headers"])
    ).status_code == 403
    reloaded = await env["client"].post(endpoint, headers=env["admin_headers"])
    assert reloaded.status_code == 200
    result = reloaded.json()
    assert result["command_aliases"] == saved["command_saved"]["command_aliases"]
    assert result["push_version"] == saved["push_version"]


async def test_command_expected_fields_and_retry(api_env):
    env = api_env
    old = (await _read(env, GENERAL))["command_saved"]

    def triggers(value):
        return {"command_aliases": {"status": {"triggers": value}}}

    original = triggers(old["command_aliases"]["status"]["triggers"])
    first = {**triggers(["first-status"]), "command_expected": original}
    second = {**triggers(["second-status"]), "command_expected": original}
    await _patch(env, first, GENERAL)
    await _patch(env, first, GENERAL)
    await _patch(env, second, GENERAL, status=409)
    disabled = {"command_aliases": {"status": {"enabled": False}}}
    await _patch(
        env,
        {
            **disabled,
            "command_expected": {"command_aliases": {"status": {"enabled": True}}},
        },
        GENERAL,
    )
    await _patch(env, {**first, "command_expected": disabled}, GENERAL, status=400)
    await _patch(env, {"command_expected": original}, GENERAL, status=400)
    row = (await _read(env, GENERAL))["command_saved"]["command_aliases"]["status"]
    assert row == {"triggers": ["first-status"], "enabled": False}


async def test_prefix_conflict_does_not_commit_combined_patch_or_replay(api_env):
    env = api_env
    saved = (await _read(env, GENERAL))["command_saved"]
    original = {"command_extra_prefixes": saved["command_extra_prefixes"]}
    change = {
        "command_extra_prefixes": ["!"],
        "command_expected": original,
        TIMEOUT: 99,
        "command_id": "prefix-conflict",
    }
    await _patch(env, {"command_extra_prefixes": ["Go"]}, GENERAL)
    await _patch(env, change, GENERAL, status=409)
    await _patch(env, original, GENERAL)
    await _patch(env, change, GENERAL, status=409)
    row = await _read(env, GENERAL)
    assert (
        row[TIMEOUT] == 0 and row["push_version"] == 0 and row["command_saved"] == saved
    )
