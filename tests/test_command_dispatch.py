"""Command ownership during a real, local NoneBot handle_event dispatch."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nonebot
import nonebot.message
import pytest
from ai_image_helpers import image_event
from nonebot.adapters.onebot.v11 import Bot
from nonebot.exception import FinishedException
from nonebot.message import handle_event

import shared.status_check_policy as status_policy
from plugins import ai_image_detector, live_monitor, rust_rcon
from plugins.status_check import status_checker
from shared.config.command_aliases import normalize_command_aliases
from shared.config.rust_rcon import RustRconBindingRecord
from shared.config.rust_rcon_custom import RustRconCustomCommandRecord
from shared.config.rust_rcon_policy import RustRconGroupPolicyRecord
from shared.config.types import AppConfigSnapshot

pytestmark = pytest.mark.asyncio


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(nonebot.get_driver().config, "command_start", {"/"})
    monkeypatch.setattr(nonebot.message, "_event_preprocessors", set())
    monkeypatch.setattr(nonebot.message, "_event_postprocessors", set())
    state = SimpleNamespace(
        bot=Bot(SimpleNamespace(get_name=lambda: "onebot11"), "999"),
        snapshot=AppConfigSnapshot(
            command_aliases=normalize_command_aliases({}),
            status_check_allowed_qq=["123"],
        ),
    )
    service = SimpleNamespace(get_snapshot=lambda: state.snapshot)
    for module in (ai_image_detector, status_checker, live_monitor, rust_rcon):
        monkeypatch.setattr(module, "get_config_service", lambda: service)
    monkeypatch.setattr("shared.config.service.get_config_service", lambda: service)
    return state


@pytest.mark.parametrize("direct", [False, True])
async def test_alias_transfer_only_affects_next_dispatch(runtime, monkeypatch, direct):
    monkeypatch.setattr(
        nonebot.message,
        "matchers",
        {5: [status_checker.status_cmd], 10: [live_monitor.list_monitor_cmd]},
    )
    event = image_event("!status")
    replies = []

    async def reply(matcher, *_):
        replies.append(matcher)
        runtime.snapshot = replace(
            runtime.snapshot,
            command_aliases=normalize_command_aliases(
                {
                    "status": {"triggers": ["new"]},
                    "live_monitor_list": {"triggers": ["status"]},
                }
            ),
        )
        raise FinishedException

    monkeypatch.setattr(status_checker, "get_bot_status", AsyncMock(return_value="ok"))
    monkeypatch.setattr(status_checker, "send_matcher_reply", reply)
    monkeypatch.setattr(live_monitor, "send_matcher_reply", reply)
    monkeypatch.setattr(
        live_monitor.Config,
        "from_service",
        lambda: SimpleNamespace(live_monitor_mapping={}),
    )
    if direct:
        with pytest.raises(FinishedException):
            await status_checker.handle_status_command(runtime.bot, event)
        await live_monitor.handle_list_monitor(runtime.bot, event)
    else:
        await handle_event(runtime.bot, event)
    assert replies == [status_checker.status_cmd]
    # 即使调用方复用同一个事件对象，下一次分发也应读取新配置。
    await handle_event(runtime.bot, event)
    assert replies == [status_checker.status_cmd, live_monitor.list_monitor_cmd]


async def test_status_rechecks_permission_before_reply(runtime, monkeypatch):
    monkeypatch.setattr(nonebot.message, "matchers", {5: [status_checker.status_cmd]})
    reply = AsyncMock()
    monkeypatch.setattr(status_checker, "send_matcher_reply", reply)
    monkeypatch.setattr(status_checker, "get_bot_status", AsyncMock(return_value="ok"))

    async def revoke_after_matching(bot, event, snapshot):
        runtime.snapshot = replace(snapshot, status_check_allowed_qq=[])
        return True

    monkeypatch.setattr(status_policy, "is_status_check_allowed", revoke_after_matching)
    await handle_event(runtime.bot, image_event("status"))
    assert not runtime.snapshot.status_check_allowed_qq
    reply.assert_not_awaited()


async def test_ai_casefold_preserves_the_matching_prefixes(runtime, monkeypatch):
    monkeypatch.setattr(
        nonebot.message, "matchers", {5: [ai_image_detector.ai_image_command]}
    )
    send = AsyncMock()
    monkeypatch.setattr(ai_image_detector, "send_event_message", send)
    runtime.snapshot = replace(runtime.snapshot, command_extra_prefixes=["!"])

    async def reload_during_matching(bot, event, snapshot):
        runtime.snapshot = replace(
            snapshot,
            command_extra_prefixes=["~"],
            command_aliases=normalize_command_aliases(
                {"ai_image_detect": {"triggers": ["new"]}}
            ),
        )
        return False

    monkeypatch.setattr(
        status_policy, "is_status_check_allowed", reload_during_matching
    )
    await handle_event(runtime.bot, image_event("~AI吗", scope="private"))
    send.assert_not_awaited()
    await handle_event(runtime.bot, image_event("~NEW", scope="private"))
    send.assert_awaited_once()


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize(
    "change", ["add_prefix", "remove_prefix", "revoke", "rename", "disable"]
)
async def test_rcon_uses_event_prefixes_and_current_permissions(
    runtime, monkeypatch, custom, change
):
    monkeypatch.setattr(
        nonebot.message,
        "matchers",
        {5: [status_checker.status_cmd], 10: [rust_rcon.rust_rcon_cmd]},
    )
    execute = AsyncMock()
    monkeypatch.setattr(rust_rcon, "_execute_and_reply", execute)
    binding = RustRconBindingRecord(
        id=1,
        alias="server",
        host="localhost",
        port=28016,
        password="",
        allowed_qq_ids=("123",),
    )
    command = RustRconCustomCommandRecord(
        id=1, name="info", template="ping", binding_id=1, allowed_qq_ids=("123",)
    )
    runtime.snapshot = replace(
        runtime.snapshot,
        command_extra_prefixes=[] if change == "add_prefix" else ["~"],
        rust_rcon_group_policies={
            "456": RustRconGroupPolicyRecord("456", enabled=True)
        },
        rust_rcon_bindings=[binding],
        rust_rcon_custom_commands=[command],
    )

    async def reload_during_matching(bot, event, snapshot):
        allowed = () if change == "revoke" else ("123",)
        runtime.snapshot = replace(
            snapshot,
            command_extra_prefixes=[] if change == "remove_prefix" else ["~"],
            rust_rcon_bindings=[
                replace(
                    binding,
                    alias="other" if change == "rename" else binding.alias,
                    enabled=change != "disable",
                    allowed_qq_ids=allowed,
                )
            ],
            rust_rcon_custom_commands=[
                replace(
                    command,
                    name="changed" if change == "rename" else command.name,
                    allowed_qq_ids=allowed,
                )
            ],
        )
        return False

    monkeypatch.setattr(
        status_policy, "is_status_check_allowed", reload_during_matching
    )
    event = image_event("~info" if custom else "~server ping")
    event.to_me = True
    before = runtime.snapshot
    await handle_event(runtime.bot, event)
    assert runtime.snapshot is not before
    assert execute.await_count == int(change == "remove_prefix")
