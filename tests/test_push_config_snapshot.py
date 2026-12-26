"""Combined settings commands, event-scoped prefixes and pending policy limits."""

import asyncio
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as _api_env
from test_push_admin_auto import _stage
from test_push_admin_contract import _api, _onebot, _selection
from test_push_policy import GENERAL, INTERVAL, PUSH, RATE, TIMEOUT, _patch, _read

from shared.db.models import PushCommand

api_env = _api_env


async def test_two_failed_reloads_preserve_tightest_manual_interval(
    api_env, monkeypatch
):
    env = api_env
    cfg, dispatcher = env["cfg"], env["dispatcher"]
    await _patch(env, {RATE: False, INTERVAL: 1})

    async def fail():
        raise RuntimeError("isolated simulated reload failure")

    calls = []

    async def fake_onebot(*, group_id, message):
        calls.append((group_id, str(message), monotonic()))
        return {"message_id": len(calls)}

    _onebot(env, monkeypatch, fake_onebot)
    manual_rows = []
    for event_id in ("901", "904"):
        pending = await env["store"].enqueue(
            replace(_claim_request("10002"), event_id=event_id)
        )
        manual_rows.append(await _api(env, f"queue/{pending.item_id}"))

    with monkeypatch.context() as patches:
        patches.setattr(cfg, "load", fail)
        await _patch(env, {RATE: True, INTERVAL: 12}, PUSH, status=503)
        strict = await _read(env)
        assert not strict["push_synced"] and strict["release_interval_seconds"] == 12
        first = await _stage(env, replace(_claim_request("10001"), event_id="902"))
        assert first.auto_rate_limit_enabled and first.interval_seconds == 12
        dispatcher.start_auto(first)
        await asyncio.wait_for(dispatcher.wait_for_batch(first.batch_id), 4)
        assert (
            not calls
            and (await _api(env, f"queue/{first.item_id}"))["status"] == "pending"
        )
        await _patch(env, {RATE: False, INTERVAL: 2}, GENERAL, status=503)
        relaxed = await _read(env)
        assert not relaxed["push_synced"]
        assert (
            strict["push_effective_version"] == relaxed["push_effective_version"] == 1
        )
        assert relaxed["release_interval_seconds"] == 12
        second = await _stage(env, replace(_claim_request("10001"), event_id="903"))
        assert not second.auto_rate_limit_enabled
        dispatcher.start_auto(second)
        await asyncio.wait_for(dispatcher.wait_for_batch(second.batch_id), 4)
        assert (
            not calls
            and (await _api(env, f"queue/{second.item_id}"))["status"] == "pending"
        )
        old_confirm = {
            "items": [_selection(row) for row in manual_rows],
            "expected_interval_seconds": 12,
            "command_id": "previous-preview",
        }
        await _api(
            env,
            "queue/release",
            {
                **old_confirm,
                "expected_interval_seconds": 2,
                "command_id": "fast-preview",
            },
            status=409,
        )
        result = await _api(env, "queue/release", old_confirm)
        assert result["batch"]["interval_seconds"] == 12
        await asyncio.wait_for(dispatcher.wait_for_batch(result["batch"]["id"]), 24)
        assert [row[1] for row in calls] == ["901", "904"]
        gap = calls[1][2] - calls[0][2]
        assert gap >= 11.99
    await cfg.reload()
    synced = await _read(env)
    assert synced["push_synced"] and synced["release_interval_seconds"] == 2
    print(
        f"reload failures: applied v1 throughout; manual stays at 12; "
        f"auto plans enabled -> disabled, both held pending; "
        f"fake OneBot manual same-target gap {gap:.3f}s"
    )


async def test_failed_mixed_command_stays_rejected_after_alias_conflict_clears(api_env):
    env = api_env
    await _patch(env, {TIMEOUT: 90})
    rejected = {
        TIMEOUT: 0,
        "expected": {TIMEOUT: 90},
        "command_id": "cannot-claim-occupied-trigger",
        "command_aliases": {"status": {"triggers": ["监控列表"]}},
    }
    response = await env["client"].patch(
        GENERAL, headers=env["admin_headers"], json=rejected
    )
    assert response.status_code == 400 and "触发词冲突" in response.text
    async with env["dispatcher"].session() as db:
        assert await db.scalar(select(func.count()).select_from(PushCommand)) == 1
    unchanged = await _read(env, GENERAL)
    assert unchanged[TIMEOUT] == 90 and unchanged["push_version"] == 1
    await _patch(
        env,
        {"command_aliases": {"live_monitor_list": {"triggers": ["本地监控查询"]}}},
        GENERAL,
    )
    await _patch(env, rejected, GENERAL, status=400)
    assert (await _read(env))[TIMEOUT] == 90
    applied = await _patch(
        env, {**rejected, "command_id": "fresh-confirmation"}, GENERAL
    )
    assert applied[TIMEOUT] == 0 and applied["push_applied"]
    assert applied["push_version"] == 2


@pytest.fixture
def status_handler():
    # Import before api_env patches the global service factory. Otherwise the
    # plugin keeps a reference to a disposed test database after this test.
    import nonebot

    nonebot.init()
    from plugins.status_check import status_checker

    return status_checker


async def test_status_handler_cannot_mix_old_trigger_and_new_prefix(
    status_handler, api_env, monkeypatch
):
    import shared.status_check_policy as permission
    from shared.config.command_aliases import command_prefixes, match_plain
    from shared.status_check_policy import is_status_check_allowed

    env = api_env
    cfg = env["cfg"]
    status_checker = status_handler
    monkeypatch.setattr(status_checker, "get_config_service", lambda: cfg)
    old_config = {
        "command_aliases": {"status": {"triggers": ["local-old"]}},
        "command_extra_prefixes": ["!"],
        "status_check_allowed_qq": ["10001"],
    }
    new_config = {
        "command_aliases": {"status": {"triggers": ["local-new"]}},
        "command_extra_prefixes": ["~"],
    }
    await _patch(env, old_config, GENERAL)
    old = cfg.get_snapshot()
    text = "~local-old"
    permissions_started, resume = asyncio.Event(), asyncio.Event()
    original = is_status_check_allowed
    replies = []

    async def wait(bot, event, snapshot):
        if not permissions_started.is_set():
            assert snapshot is old
            permissions_started.set()
            await resume.wait()
        return await original(bot, event, snapshot)

    async def fake_status():
        return "local-only status"

    async def fake_send(_matcher, _bot, _event, message):
        replies.append(message)

    monkeypatch.setattr(permission, "is_status_check_allowed", wait)
    monkeypatch.setattr(status_checker, "get_bot_status", fake_status)
    monkeypatch.setattr(status_checker, "send_matcher_reply", fake_send)
    # Use a normal OneBot private event and stub only reply transport.
    from nonebot.adapters.onebot.v11 import Message, PrivateMessageEvent

    event = PrivateMessageEvent(
        time=1,
        self_id=10000,
        post_type="message",
        message_type="private",
        sub_type="friend",
        message_id=1,
        user_id=10001,
        message=Message(text),
        original_message=Message(text),
        raw_message=text,
        font=0,
        sender={"user_id": 10001},
        to_me=True,
    )
    assert not match_plain(
        text,
        "status",
        old.command_aliases,
        prefixes=command_prefixes(old.command_extra_prefixes),
    )
    task = asyncio.create_task(
        status_checker.handle_status_command(SimpleNamespace(), event)
    )
    try:
        await asyncio.wait_for(permissions_started.wait(), 4)
        await _patch(env, new_config, GENERAL)
        current = cfg.get_snapshot()
        assert not match_plain(
            text,
            "status",
            current.command_aliases,
            prefixes=command_prefixes(current.command_extra_prefixes),
        )
    finally:
        resume.set()
        await asyncio.wait_for(task, 4)
    assert not replies
