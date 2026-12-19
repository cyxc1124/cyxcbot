"""Tests for monitor notification delivery results and retry behavior."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nonebot.adapters.onebot.v11.message import Message

from shared.notify.delivery import DeliveryResult, TargetDelivery, aggregate_by_target

ROOT = Path(__file__).resolve().parents[1]


PLUGINS_ROOT = ROOT / "plugins"
DYNAMIC_MONITOR_ROOT = PLUGINS_ROOT / "dynamic_monitor"
LIVE_MONITOR_ROOT = PLUGINS_ROOT / "live_monitor"


def _ensure_package(monkeypatch, name: str, path: Path) -> types.ModuleType:
    if name in sys.modules:
        module = sys.modules[name]
        if not getattr(module, "__path__", None):
            monkeypatch.setattr(module, "__path__", [str(path)], raising=False)
        return module
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _load_module(monkeypatch, qualified_name: str, plugin_root: Path, filename: str):
    path = plugin_root / filename
    spec = importlib.util.spec_from_file_location(
        qualified_name,
        path,
        submodule_search_locations=[str(plugin_root)],
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # 还原动态加载的模块，避免后续用例拿到不同于插件引用的发送器。
    monkeypatch.setitem(sys.modules, qualified_name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dynamic_sender_module(monkeypatch):
    _ensure_package(monkeypatch, "plugins", PLUGINS_ROOT)
    _ensure_package(monkeypatch, "plugins.dynamic_monitor", DYNAMIC_MONITOR_ROOT)
    return _load_module(
        monkeypatch,
        "plugins.dynamic_monitor.sender",
        DYNAMIC_MONITOR_ROOT,
        "sender.py",
    )


@pytest.fixture
def live_models_module(monkeypatch):
    _ensure_package(monkeypatch, "plugins", PLUGINS_ROOT)
    _ensure_package(monkeypatch, "plugins.live_monitor", LIVE_MONITOR_ROOT)
    return _load_module(
        monkeypatch,
        "plugins.live_monitor.models",
        LIVE_MONITOR_ROOT,
        "models.py",
    )


@pytest.fixture
def dynamic_monitor_module(monkeypatch):
    _ensure_package(monkeypatch, "plugins", PLUGINS_ROOT)
    _ensure_package(monkeypatch, "plugins.dynamic_monitor", DYNAMIC_MONITOR_ROOT)
    for name, stub in {
        "nonebot_plugin_apscheduler": MagicMock(scheduler=MagicMock()),
        "nonebot_plugin_orm": MagicMock(get_session=MagicMock()),
        "utils.screenshot": MagicMock(
            init_screenshot_service=AsyncMock(),
            close_screenshot_service=AsyncMock(),
            get_dynamic_screenshot=AsyncMock(),
        ),
    }.items():
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, stub)
    _load_module(
        monkeypatch,
        "plugins.dynamic_monitor.config",
        DYNAMIC_MONITOR_ROOT,
        "config.py",
    )
    _load_module(
        monkeypatch,
        "plugins.dynamic_monitor.sender",
        DYNAMIC_MONITOR_ROOT,
        "sender.py",
    )
    module = _load_module(
        monkeypatch,
        "plugins.dynamic_monitor.dynamic_monitor",
        DYNAMIC_MONITOR_ROOT,
        "dynamic_monitor.py",
    )
    monkeypatch.setattr(module.DynamicMonitorStateStore, "persist", AsyncMock())
    return module


@pytest.fixture
def x_monitor_module(dynamic_monitor_module, monkeypatch):
    root = PLUGINS_ROOT / "x_monitor"
    _ensure_package(monkeypatch, "plugins.x_monitor", root)
    return _load_module(
        monkeypatch, "plugins.x_monitor.x_monitor", root, "x_monitor.py"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["dynamic", "x"])
async def test_official_monitor_targets_route_alongside_onebot(
    kind, dynamic_monitor_module, x_monitor_module
):
    cls = (
        dynamic_monitor_module.DynamicMonitor
        if kind == "dynamic"
        else x_monitor_module.XMonitor
    )
    monitor = object.__new__(cls)
    if kind == "dynamic":
        monitor._pending_targets = {}
    groups = ["official-group"]
    monitor.config = SimpleNamespace(
        **{
            f"{kind}_monitor_mapping": {"target": groups},
            f"{kind}_monitor_user_mapping": {"target": ["official-user"]},
            f"{kind}_at_all": {},
            "enable_screenshot": False,
        }
    )
    monitor.sender = SimpleNamespace(
        build_dynamic_message=MagicMock(return_value=Message("result")),
        build_tweet_message=MagicMock(return_value=Message("result")),
        plan_fingerprint=MagicMock(return_value="plan"),
        send_message=AsyncMock(
            side_effect=lambda message, groups, users, **kwargs: DeliveryResult(
                [TargetDelivery("group", target, True) for target in groups]
                + [TargetDelivery("user", target, True) for target in users]
            )
        ),
    )
    monitor._pending_tweet_delivery = {
        "target": ("tweet", "", [("official-group", 0)], [])
    }
    monitor.last_tweet_ids = {}
    monitor._fetch_dynamic_screenshot = AsyncMock(return_value=None)
    monitor._resolve_author_name = AsyncMock(return_value="author")
    monitor.session = None
    monitor._persist_state = AsyncMock()
    item = SimpleNamespace(
        id="new-item",
        name="author",
        media_items=[],
        media_urls=[],
        get_type_description=lambda: "text",
    )
    send = (
        monitor._send_dynamic_notification
        if kind == "dynamic"
        else monitor._send_tweet_notification
    )
    assert await send("target", item)
    assert monitor.sender.send_message.await_args.args[1:3] == (
        ["official-group"],
        ["official-user"],
    )
    groups.append("1001")
    item.id = "next-item"
    assert await send("target", item)
    assert monitor.sender.send_message.await_args.args[1:3] == (
        ["official-group", "1001"],
        ["official-user"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("remove_all", [False, True])
async def test_x_mapping_reload_during_plan_persist_filters_old_targets(
    x_monitor_module, legacy, remove_all
):
    from utils.x_api.models import TweetItem

    monitor = object.__new__(x_monitor_module.XMonitor)
    monitor.config = SimpleNamespace(
        x_monitor_mapping={"author": ["removed-group", "kept-group"]},
        x_monitor_user_mapping={"author": ["removed-user", "kept-user"]},
        x_at_all={},
    )
    monitor.sender = SimpleNamespace(
        build_tweet_message=MagicMock(return_value=Message("caption")),
        plan_fingerprint=MagicMock(return_value="plan"),
        send_message=AsyncMock(
            side_effect=lambda message, groups, users, **kwargs: DeliveryResult(
                [TargetDelivery("group", target, True) for target in groups]
                + [TargetDelivery("user", target, True) for target in users]
            )
        ),
    )
    monitor._pending_tweet_delivery = {}
    if legacy:
        monitor._pending_tweet_delivery["author"] = (
            "200",
            "plan",
            [("removed-group", 1), ("kept-group", 2)],
            [("removed-user", 1), ("kept-user", 2)],
        )
    monitor.last_tweet_ids = {"author": "100"}
    monitor.session = None
    first = True

    async def persist(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            monitor.config.x_monitor_mapping["author"] = (
                [] if remove_all else ["kept-group"]
            )
            monitor.config.x_monitor_user_mapping["author"] = (
                [] if remove_all else ["kept-user"]
            )

    monitor._persist_state = persist
    tweet = TweetItem(
        id="200",
        text="caption",
        created_at="",
        username="author",
        name="Author",
        url="",
    )
    assert await monitor._send_tweet_notification("author", tweet)
    if remove_all:
        monitor.sender.send_message.assert_not_awaited()
    else:
        assert monitor.sender.send_message.await_args.args[1:3] == (
            ["kept-group"],
            ["kept-user"],
        )
    assert monitor.last_tweet_ids["author"] == "200"
    assert not monitor._pending_tweet_delivery


@pytest.fixture
def x_reload_delivery(x_monitor_module, monkeypatch):
    from nonebot.adapters.onebot.v11 import MessageSegment

    from shared.adapter import outbound
    from utils.x_api.models import TweetItem

    monitor = x_monitor_module.XMonitor(
        SimpleNamespace(
            x_monitor_mapping={
                "author": ["current-group", "later-group", "kept-group"]
            },
            x_monitor_user_mapping={"author": ["later-user", "kept-user"]},
            x_at_all={},
        )
    )
    monitor.last_tweet_ids = {"author": "100"}
    monitor.sender = x_monitor_module.XSender()
    monitor.sender.build_tweet_message = MagicMock(
        return_value=Message(
            [
                MessageSegment.text("first"),
                MessageSegment.image(b"image"),
                MessageSegment.text("last"),
            ]
        )
    )
    monitor._persist_state = AsyncMock()
    bot = SimpleNamespace(send_to_group=AsyncMock(), send_to_c2c=AsyncMock())
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_official_locks", {})
    monkeypatch.setitem(
        monitor.sender.send_message.__func__.__globals__,
        "messaging_bots",
        lambda: [bot],
    )
    tweet = TweetItem(
        id="200",
        text="caption",
        created_at="",
        username="author",
        name="Author",
        url="",
    )
    return monitor, bot, tweet, outbound


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_current", [False, True])
@pytest.mark.parametrize("retry_kept", [False, True])
async def test_x_mapping_reload_after_ack_stops_removed_and_resumes_kept(
    x_reload_delivery, remove_current, retry_kept
):
    monitor, bot, tweet, _ = x_reload_delivery
    persisted = []

    async def persist(*args, **kwargs):
        persisted.append(monitor._pending_tweet_delivery.get("author"))
        if len(persisted) == 2:
            monitor.config.x_monitor_mapping["author"] = (
                [] if remove_current else ["current-group"]
            ) + ["kept-group"]
            monitor.config.x_monitor_user_mapping["author"] = ["kept-user"]
            await asyncio.sleep(0)

    monitor._persist_state = persist
    failed_once = False

    async def send_group(*, group_openid, message, msg_seq):
        nonlocal failed_once
        if (
            retry_kept
            and group_openid == "kept-group"
            and msg_seq == 2
            and not failed_once
        ):
            failed_once = True
            raise RuntimeError("temporary failure")

    bot.send_to_group.side_effect = send_group
    delivered = await monitor._send_tweet_notification(
        "author", tweet, check_generation=0
    )
    assert delivered is not retry_kept
    assert ("current-group", 1) in persisted[1][2]
    if retry_kept:
        assert monitor.last_tweet_ids["author"] == "100"
        groups, users = monitor._pending_tweet_delivery["author"][2:]
        assert ("kept-group", 1) in groups
        assert all(target == "kept-group" or offset == -1 for target, offset in groups)
        assert users == [("kept-user", -1)]
        assert await monitor._send_tweet_notification(
            "author", tweet, check_generation=0
        )
    group_calls = bot.send_to_group.await_args_list
    assert not any(call.kwargs["group_openid"] == "later-group" for call in group_calls)
    assert [
        call.kwargs["msg_seq"]
        for call in group_calls
        if call.kwargs["group_openid"] == "current-group"
    ] == ([1] if remove_current else [1, 2, 3])
    assert [
        call.kwargs["msg_seq"]
        for call in group_calls
        if call.kwargs["group_openid"] == "kept-group"
    ] == ([1, 2, 2, 3] if retry_kept else [1, 2, 3])
    assert [call.kwargs["openid"] for call in bot.send_to_c2c.await_args_list] == [
        "kept-user"
    ] * 3
    assert monitor.last_tweet_ids["author"] == "200"
    assert not monitor._pending_tweet_delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_kind", ["pacing", "retry", "media"])
async def test_x_mapping_reload_during_official_wait_stops_api(
    x_reload_delivery, monkeypatch, wait_kind
):
    import time

    monitor, bot, tweet, outbound = x_reload_delivery
    sleep = asyncio.sleep

    def remove_targets():
        monitor.config.x_monitor_mapping["author"] = ["kept-group"]
        monitor.config.x_monitor_user_mapping["author"] = ["kept-user"]

    if wait_kind == "media":
        materialize = outbound._materialize_media
        first = True

        async def download(value):
            nonlocal first
            if first:
                first = False
                remove_targets()
                await sleep(0)
            return await materialize(value)

        monkeypatch.setattr(outbound, "_materialize_media", download)
    else:

        async def wait(_):
            remove_targets()
            await sleep(0)

        monkeypatch.setattr(outbound.asyncio, "sleep", wait)
        if wait_kind == "pacing":
            monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 3)
            outbound._official_last_sent["current-group"] = time.monotonic()
        else:

            async def reject(*, group_openid, message, msg_seq):
                if group_openid == "current-group":
                    raise RuntimeError("40034100")

            bot.send_to_group.side_effect = reject

    assert await monitor._send_tweet_notification("author", tweet, check_generation=0)
    assert [
        call.kwargs["msg_seq"]
        for call in bot.send_to_group.await_args_list
        if call.kwargs["group_openid"] == "current-group"
    ] == ([] if wait_kind == "pacing" else [1])
    assert not any(
        call.kwargs["group_openid"] == "later-group"
        for call in bot.send_to_group.await_args_list
    )
    assert [call.kwargs["openid"] for call in bot.send_to_c2c.await_args_list] == [
        "kept-user"
    ] * 3
    assert monitor.last_tweet_ids["author"] == "200"
    assert not monitor._pending_tweet_delivery


@pytest.mark.asyncio
async def test_x_mapping_reload_during_onebot_prefix_wait_stops_api(
    x_reload_delivery, monkeypatch
):
    monitor, _, tweet, outbound = x_reload_delivery
    monitor.config.x_monitor_mapping["author"] = ["1001", "1002"]
    monitor.config.x_monitor_user_mapping["author"] = []
    monitor.config.x_at_all = {"author": True}
    monitor.sender.build_tweet_message.return_value = Message("caption")
    bot = SimpleNamespace(send_group_msg=AsyncMock())
    sender_globals = monitor.sender.send_message.__func__.__globals__
    monkeypatch.setitem(sender_globals, "messaging_bots", lambda: [bot])
    monkeypatch.setitem(sender_globals, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])

    async def prefix(*args, **kwargs):
        monitor.config.x_monitor_mapping["author"] = ["1002"]
        await asyncio.sleep(0)
        return Message("prefix")

    monkeypatch.setitem(sender_globals, "resolve_at_all_prefix", prefix)
    assert await monitor._send_tweet_notification("author", tweet, check_generation=0)
    assert [call.kwargs["group_id"] for call in bot.send_group_msg.await_args_list] == [
        1002,
        1002,
    ]
    assert not monitor._pending_tweet_delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_x_plan_change_then_cancel_resets_offsets_before_persisting(
    x_monitor_module, monkeypatch, legacy
):
    from nonebot.adapters.onebot.v11 import MessageSegment

    from utils.x_api.models import TweetItem

    monitor = object.__new__(x_monitor_module.XMonitor)
    monitor.config = SimpleNamespace(
        x_monitor_mapping={"author": ["group-openid"]},
        x_monitor_user_mapping={"author": []},
        x_at_all={"author": True},
    )
    monitor.sender = x_monitor_module.XSender()
    message = Message([MessageSegment.text("caption"), MessageSegment.image(b"image")])
    monitor.sender.build_tweet_message = MagicMock(return_value=message)
    old_fp = (
        "ti"
        if legacy
        else monitor.sender.plan_fingerprint(message, at_all_enabled=False)
    )
    monitor._pending_tweet_delivery = {
        "author": ("200", old_fp, [("group-openid", 1)], [])
    }
    monitor.last_tweet_ids = {"author": "100"}
    monitor.session = None
    persisted = []

    async def persist(*args, **kwargs):
        persisted.append(monitor._pending_tweet_delivery["author"])
        raise asyncio.CancelledError

    monitor._persist_state = persist
    tweet = TweetItem(
        id="200",
        text="caption",
        created_at="",
        username="author",
        name="Author",
        url="",
    )
    with pytest.raises(asyncio.CancelledError):
        await monitor._send_tweet_notification("author", tweet)
    assert persisted[0][1] == monitor.sender.plan_fingerprint(
        message, at_all_enabled=True
    )
    assert persisted[0][2] == [("group-openid", 0)]
    monkeypatch.setitem(
        monitor.sender.send_to_groups.__func__.__globals__,
        "messaging_bots",
        lambda: [object()],
    )
    send = AsyncMock()
    monkeypatch.setitem(
        monitor.sender._send_official_batches.__func__.__globals__, "send_group", send
    )
    result = await monitor.sender.send_message(
        message,
        ["group-openid"],
        [],
        at_all_enabled=True,
        group_starts={"group-openid": 0},
        expected_fingerprint=persisted[0][1],
    )
    assert result.all_succeeded
    assert send.await_args.kwargs["start"] == 0
    assert "caption" in send.await_args.args[1].extract_plain_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("is_pinned", [False, True])
async def test_dynamic_official_partial_retry_keeps_snapshot_and_resumes_parts(
    scope,
    is_pinned,
    dynamic_monitor_module,
    dynamic_sender_module,
    monkeypatch,
):
    from nonebot.adapters.onebot.v11 import MessageSegment

    from shared.adapter import outbound
    from shared.adapter.qq_errors import LoggedQQApiError

    monitor = object.__new__(dynamic_monitor_module.DynamicMonitor)
    monitor._pending_targets = {}
    monitor.config = SimpleNamespace(
        dynamic_monitor_mapping={"111": ["group-openid"] if scope == "group" else []},
        dynamic_monitor_user_mapping={
            "111": ["user-openid"] if scope == "user" else []
        },
        dynamic_at_all={},
        enable_screenshot=True,
    )
    monitor._resolve_author_name = AsyncMock(return_value="author")
    monitor._fetch_dynamic_screenshot = AsyncMock(return_value=b"original-image")
    monitor._persist_state = AsyncMock()
    monitor.sender = dynamic_sender_module.DynamicSender()
    monitor.sender.build_dynamic_message = MagicMock(
        return_value=Message(
            [
                MessageSegment.text("original-caption"),
                MessageSegment.image(b"original-image"),
            ]
        )
    )
    accepted = []
    failed = False

    async def send(**kwargs):
        nonlocal failed
        message = kwargs["message"]
        segment = message[0]
        if segment.type == "file_image" and not failed:
            failed = True
            raise LoggedQQApiError(50055001, "临时发送失败")
        accepted.append(
            (
                segment.type,
                message.extract_plain_text()
                if segment.type == "text"
                else segment.data["content"],
            )
        )

    bot = SimpleNamespace(send_to_group=send, send_to_c2c=send)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    dynamic = SimpleNamespace(id=200, uid="111", get_type_description=lambda: "text")
    assert not await monitor._send_dynamic_notification("111", dynamic, is_pinned)
    pending = monitor._pending_targets[("111", 200, is_pinned)]
    starts = pending.group_starts if scope == "group" else pending.user_starts
    assert starts[f"{scope}-openid"] == 1

    monitor.config.enable_screenshot = False
    monitor.config.dynamic_at_all["111"] = True
    monitor.sender.build_dynamic_message.return_value = Message("changed-template")
    assert await monitor._send_dynamic_notification("111", dynamic, is_pinned)
    assert accepted == [("text", "original-caption"), ("file_image", b"original-image")]
    monitor._fetch_dynamic_screenshot.assert_awaited_once()
    monitor.sender.build_dynamic_message.assert_called_once()
    completed = monitor._pending_targets[("111", 200, is_pinned)]
    assert not completed.groups and not completed.users


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_latest_dynamic", "get_pinned_dynamic"])
@pytest.mark.parametrize("has_dynamic", [False, True])
async def test_dynamic_query_returns_message_for_event_reply(
    method, has_dynamic, dynamic_monitor_module
):
    monitor = object.__new__(dynamic_monitor_module.DynamicMonitor)
    monitor.config = SimpleNamespace(bilibili_cookie="", enable_screenshot=False)
    dynamic = SimpleNamespace(
        id=1,
        uid="123",
        timestamp=1,
        is_pinned=False,
        type=1,
        get_type_description=lambda: "text",
    )
    monitor.fetcher = SimpleNamespace(
        fetch_user_dynamics=AsyncMock(
            return_value=([dynamic], 1) if has_dynamic else ([], None)
        )
    )
    reply = Message("query result")
    monitor.sender = SimpleNamespace(
        build_dynamic_message=MagicMock(return_value=reply), send_to_groups=AsyncMock()
    )
    monitor._fetch_dynamic_screenshot = AsyncMock(return_value=None)
    monitor._resolve_author_name = AsyncMock(return_value="author")
    result = await getattr(monitor, method)("123")
    assert isinstance(result, Message)
    if has_dynamic:
        assert result == reply
    else:
        assert "暂无" in str(result)
    monitor.sender.send_to_groups.assert_not_awaited()


@pytest.mark.parametrize(
    ("targets", "all_succeeded", "any_succeeded", "all_failed"),
    [
        ([], False, False, False),
        ([TargetDelivery("group", "1", True)], True, True, False),
        ([TargetDelivery("group", "1", False, "err")], False, False, True),
        (
            [
                TargetDelivery("group", "1", True),
                TargetDelivery("user", "2", False, "err"),
            ],
            False,
            True,
            False,
        ),
    ],
)
def test_delivery_result_properties(
    targets, all_succeeded, any_succeeded, all_failed
) -> None:
    result = DeliveryResult(targets=targets)
    assert result.attempted == bool(targets)
    assert result.all_succeeded is all_succeeded
    assert result.any_succeeded is any_succeeded
    assert result.all_failed is all_failed


def test_aggregate_by_target_any_bot_success_counts_as_delivered() -> None:
    raw = DeliveryResult(
        targets=[
            TargetDelivery("group", "1001", True),
            TargetDelivery("group", "1001", False, "bot2 failed"),
            TargetDelivery("user", "2002", False, "bot1 failed"),
            TargetDelivery("user", "2002", True),
        ]
    )

    aggregated = aggregate_by_target(raw)

    assert len(aggregated.targets) == 2
    assert aggregated.all_succeeded
    assert all(target.success for target in aggregated.targets)


def test_aggregate_by_target_all_bots_failed_marks_target_failed() -> None:
    raw = DeliveryResult(
        targets=[
            TargetDelivery("group", "1001", False, "bot1 failed"),
            TargetDelivery("group", "1001", False, "bot2 failed"),
        ]
    )

    aggregated = aggregate_by_target(raw)

    assert len(aggregated.targets) == 1
    assert aggregated.all_failed
    assert aggregated.targets[0].error == "bot1 failed"


@pytest.mark.asyncio
async def test_dynamic_sender_no_bot_marks_all_targets_failed(
    dynamic_sender_module,
) -> None:
    sender = dynamic_sender_module.DynamicSender()
    driver = SimpleNamespace(bots={})
    with patch("nonebot.get_bots", return_value=driver.bots):
        result = await sender.send_message(Message("hi"), ["1001"], ["2002"])

    assert result.attempted
    assert result.all_failed
    assert len(result.targets) == 2
    assert all(not target.success for target in result.targets)


@pytest.mark.asyncio
async def test_dynamic_sender_all_targets_succeed(dynamic_sender_module) -> None:
    from nonebot.adapters.onebot.v11 import Bot

    sender = dynamic_sender_module.DynamicSender()
    bot = MagicMock(spec=Bot)
    bot.send_group_msg = AsyncMock()
    bot.send_private_msg = AsyncMock()
    driver = SimpleNamespace(bots={"bot": bot})

    with patch("nonebot.get_bots", return_value=driver.bots):
        result = await sender.send_message(Message("hi"), ["1001"], ["2002"])

    assert result.all_succeeded
    bot.send_group_msg.assert_awaited_once()
    bot.send_private_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_official_group_no_permission_logs_info() -> None:
    from shared.adapter.qq_errors import note_qq_api_error

    class Denied(Exception):
        code = 40034105
        message = "主动消息失败，无权限"

    with patch("shared.adapter.qq_errors.logger") as log:
        noted = note_qq_api_error(Denied(), target="GROUPOPENID")

    assert noted is not None
    assert noted.code == 40034105
    log.info.assert_called_once()
    log.warning.assert_not_called()
    log.opt.assert_not_called()


def test_qq_rate_limit_logs_warning() -> None:
    from shared.adapter.qq_errors import note_qq_api_error

    class Limited(Exception):
        code = 40034100
        message = "主动消息发送超过频控限制"

    with patch("shared.adapter.qq_errors.logger") as log:
        noted = note_qq_api_error(Limited(), target="GROUPOPENID")

    assert noted is not None
    log.warning.assert_called_once()
    log.info.assert_not_called()


@pytest.mark.parametrize(
    "error, terminal",
    [
        ("40034105 主动消息无权限", True),
        ("40034101 机器人不是群成员", True),
        ("40054003 机器人不是群成员", True),
        ("40034006 消息内容违规", True),
        ("40054007 消息长度超限", True),
        ("304036 无 Markdown 模板权限", True),
        ("22006 消息类型与内容不匹配", True),
        ("40034100 主动消息超过频控", False),
        ("40034004 富媒体转存失败", False),
        ("304080 文件信息无效", False),
        ("40054006 验证好友关系失败", False),
        ("40054016 机器人已下线", False),
        ("50055001 消息发送异常", False),
        ("50055002 消息发送异常", False),
        ("50055006 ARK 消息发送异常", False),
        ("999999 未知错误", False),
        ("down", False),
        (" ", False),
        (None, False),
    ],
)
def test_terminal_qq_error_text_matches_documented_rejection(error, terminal) -> None:
    from shared.adapter.qq_errors import is_terminal_qq_error_text

    assert is_terminal_qq_error_text(error) is terminal


def test_terminal_content_rejection_keeps_warning_log() -> None:
    from shared.adapter.qq_errors import is_terminal_qq_error_text, note_qq_api_error

    class Rejected(Exception):
        code = 40034006
        message = "消息内容违规"

    with patch("shared.adapter.qq_errors.logger") as log:
        noted = note_qq_api_error(Rejected(), target="GROUPOPENID")

    assert noted is not None
    assert is_terminal_qq_error_text(str(noted))
    log.warning.assert_called_once()
    log.info.assert_not_called()


def test_c2c_user_reject_logs_info() -> None:
    from shared.adapter.qq_errors import note_qq_api_error

    class Rejected(Exception):
        code = 40054013
        message = "用户拒收消息"

    with patch("shared.adapter.qq_errors.logger") as log:
        noted = note_qq_api_error(Rejected(), target="USEROPENID")

    assert noted is not None
    assert noted.code == 40054013
    log.info.assert_called_once()
    log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_dynamic_sender_partial_failure(dynamic_sender_module) -> None:
    from nonebot.adapters.onebot.v11 import Bot

    sender = dynamic_sender_module.DynamicSender()
    bot = MagicMock(spec=Bot)
    bot.send_group_msg = AsyncMock(side_effect=RuntimeError("send failed"))
    bot.send_private_msg = AsyncMock()
    driver = SimpleNamespace(bots={"bot": bot})

    with patch("nonebot.get_bots", return_value=driver.bots):
        result = await sender.send_message(Message("hi"), ["1001"], ["2002"])

    assert result.any_succeeded
    assert not result.all_succeeded
    assert result.targets[0].success is False
    assert result.targets[1].success is True


@pytest.mark.asyncio
async def test_dynamic_sender_any_bot_success_counts_as_delivered(
    dynamic_sender_module,
) -> None:
    from nonebot.adapters.onebot.v11 import Bot

    sender = dynamic_sender_module.DynamicSender()
    failing_bot = MagicMock(spec=Bot)
    failing_bot.send_group_msg = AsyncMock(side_effect=RuntimeError("not in group"))
    succeeding_bot = MagicMock(spec=Bot)
    succeeding_bot.send_group_msg = AsyncMock()
    driver = SimpleNamespace(bots={"a": failing_bot, "b": succeeding_bot})

    with patch("nonebot.get_bots", return_value=driver.bots):
        result = await sender.send_to_groups(Message("hi"), ["1001"])

    assert len(result.targets) == 1
    assert result.all_succeeded
    failing_bot.send_group_msg.assert_awaited_once()
    succeeding_bot.send_group_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_dynamic_sender_does_not_duplicate_when_first_bot_succeeds(
    dynamic_sender_module,
) -> None:
    from nonebot.adapters.onebot.v11 import Bot

    sender = dynamic_sender_module.DynamicSender()
    first_bot = MagicMock(spec=Bot)
    first_bot.send_group_msg = AsyncMock()
    second_bot = MagicMock(spec=Bot)
    second_bot.send_group_msg = AsyncMock()
    driver = SimpleNamespace(bots={"a": first_bot, "b": second_bot})

    with patch("nonebot.get_bots", return_value=driver.bots):
        result = await sender.send_to_groups(Message("hi"), ["1001"])

    assert result.all_succeeded
    first_bot.send_group_msg.assert_awaited_once()
    second_bot.send_group_msg.assert_not_awaited()


def _room_info(live_models_module, status):
    from utils.bilibili_api import RoomInfo

    return RoomInfo(
        uid=2,
        room_id=1,
        short_room_id=1,
        area_id=1,
        area_name="area",
        parent_area_id=1,
        parent_area_name="parent",
        live_status=status,
        live_start_time=100,
        online=0,
        title="title",
        cover="",
    )


def test_live_room_state_detect_without_mutating_previous_status(
    live_models_module,
) -> None:
    from utils.bilibili_api import LiveStatus

    state = live_models_module.LiveRoomState(
        room_id=1, previous_status=LiveStatus.PREPARING
    )
    began, ended, new_status, start_time = state.detect_status_change(
        _room_info(live_models_module, LiveStatus.LIVE)
    )

    assert began is True
    assert ended is False
    assert new_status == LiveStatus.LIVE
    assert start_time == 100
    assert state.previous_status == LiveStatus.PREPARING


def test_live_room_state_apply_status_after_delivery(live_models_module) -> None:
    from utils.bilibili_api import LiveStatus

    state = live_models_module.LiveRoomState(
        room_id=1, previous_status=LiveStatus.PREPARING
    )
    room_info = _room_info(live_models_module, LiveStatus.LIVE)

    state.sync_observed_status(room_info, LiveStatus.LIVE, start_time=100)

    assert state.previous_status == LiveStatus.LIVE
    assert state.room_info == room_info
    assert state.start_time == 100


def test_live_room_state_pending_flags_track_undelivered_notifications(
    live_models_module,
) -> None:
    state = live_models_module.LiveRoomState(room_id=1)
    state.pending_start = True
    state.pending_end = True

    assert state.pending_start is True
    assert state.pending_end is True


@pytest.mark.asyncio
async def test_dynamic_monitor_does_not_advance_cursor_when_send_fails(
    dynamic_monitor_module,
) -> None:
    DynamicMonitor = dynamic_monitor_module.DynamicMonitor
    config = SimpleNamespace(
        dynamic_monitor_mapping={"123": ["1001"]},
        dynamic_monitor_user_mapping={},
        dynamic_at_all={},
        bilibili_cookie="",
        enable_screenshot=False,
    )
    monitor = DynamicMonitor(config)
    monitor.is_running = True
    monitor.initialized_uids["123"] = True
    monitor.last_dynamic_ids["123"] = 10
    monitor.pinned_dynamic_ids["123"] = None
    monitor._check_generation["123"] = 0
    monitor.fetcher = MagicMock()
    monitor.sender = MagicMock()
    monitor.sender.build_dynamic_message = MagicMock(return_value=Message("hi"))
    monitor.sender.send_message = AsyncMock(
        return_value=DeliveryResult(
            targets=[TargetDelivery("group", "1001", False, "offline")]
        )
    )

    dynamic = SimpleNamespace(
        id=11,
        uid=123,
        name="tester",
        timestamp=1,
        get_type_description=MagicMock(return_value="图文"),
    )
    monitor.fetcher.resolve_user_name = AsyncMock(return_value="tester")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dynamic], None))
    monitor._persist_state = AsyncMock()

    ok = await monitor._check_user_dynamic("123")
    await monitor._drain_pending_deliveries()

    assert ok is True
    assert monitor.last_dynamic_ids["123"] == 10
    monitor._persist_state.assert_awaited_with("123", check_generation=0)
    assert monitor._pending_targets[("123", 11, False)].groups == ["1001"]


@pytest.mark.asyncio
async def test_dynamic_monitor_advances_cursor_when_send_succeeds(
    dynamic_monitor_module,
) -> None:
    DynamicMonitor = dynamic_monitor_module.DynamicMonitor
    config = SimpleNamespace(
        dynamic_monitor_mapping={"123": ["1001"]},
        dynamic_monitor_user_mapping={},
        dynamic_at_all={},
        bilibili_cookie="",
        enable_screenshot=False,
    )
    monitor = DynamicMonitor(config)
    monitor.is_running = True
    monitor.initialized_uids["123"] = True
    monitor.last_dynamic_ids["123"] = 10
    monitor.pinned_dynamic_ids["123"] = None
    monitor._check_generation["123"] = 0
    monitor.fetcher = MagicMock()
    monitor.sender = MagicMock()
    monitor.sender.build_dynamic_message = MagicMock(return_value=Message("hi"))
    monitor.sender.send_message = AsyncMock(
        return_value=DeliveryResult(targets=[TargetDelivery("group", "1001", True)])
    )

    dynamic = SimpleNamespace(
        id=11,
        uid=123,
        name="tester",
        timestamp=1,
        get_type_description=MagicMock(return_value="图文"),
    )
    monitor.fetcher.resolve_user_name = AsyncMock(return_value="tester")
    monitor.fetcher.fetch_user_dynamics = AsyncMock(return_value=([dynamic], None))
    monitor._persist_state = AsyncMock()

    ok = await monitor._check_user_dynamic("123")
    await monitor._drain_pending_deliveries()

    assert ok is True
    assert monitor.last_dynamic_ids["123"] == 11
    monitor._persist_state.assert_awaited_with("123", check_generation=0)
    assert not monitor._pending_targets


@pytest.fixture
def monitor_target_reload(dynamic_monitor_module, monkeypatch):
    # 直播的重载与分段测试在 test_live_dispatch.py 中使用真实 SQLite 计划。
    from nonebot.adapters.onebot.v11 import MessageSegment

    from shared.adapter import outbound

    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_official_locks", {})

    def make(scope, *, official=True):
        target_ids = (
            ["current", "later", "kept"] if official else ["1001", "1002", "1003"]
        )
        module = dynamic_monitor_module
        prefix = "dynamic"
        config = module.Config(
            **{
                f"{prefix}_monitor_mapping": {
                    "111": target_ids if scope == "group" else []
                },
                f"{prefix}_monitor_user_mapping": {
                    "111": target_ids if scope == "user" else []
                },
                f"{prefix}_at_all": {"111": False},
                "enable_screenshot": False,
                "use_websocket": False,
            }
        )
        monitor = module.DynamicMonitor(config)
        monitor._persist_state = AsyncMock()
        monitor._delete_persisted_state = AsyncMock()
        message = Message(
            [
                MessageSegment.text("original-caption"),
                MessageSegment.image(b"original-image"),
                MessageSegment.text("original-last"),
            ]
        )
        monitor.sender = module.DynamicSender()
        monitor._resolve_author_name = AsyncMock(return_value="author")
        monitor._fetch_dynamic_screenshot = AsyncMock(return_value=None)
        monitor.sender.build_dynamic_message = MagicMock(return_value=message)
        item = SimpleNamespace(id=200, uid="111", get_type_description=lambda: "text")
        generation = monitor._check_generation.get("111", 0)

        async def deliver():
            return await monitor._send_dynamic_notification(
                "111", item, check_generation=generation
            )

        def pending():
            return monitor._pending_targets.get(("111", 200, False))

        bot = SimpleNamespace(
            send_to_group=AsyncMock(),
            send_to_c2c=AsyncMock(),
            send_group_msg=AsyncMock(),
            send_private_msg=AsyncMock(),
        )
        monkeypatch.setattr(
            outbound, "iter_official_bots", lambda: [bot] if official else []
        )
        monkeypatch.setattr(
            outbound, "iter_onebot_bots", lambda: [] if official else [bot]
        )

        async def reload_targets(targets):
            new_config = monitor.config.model_copy(deep=True)
            mapping = getattr(
                new_config,
                f"{prefix}_monitor_{'user_mapping' if scope == 'user' else 'mapping'}",
            )
            mapping["111"] = targets
            with patch.object(module.Config, "from_service", return_value=new_config):
                await monitor.reload_config()

        async def remove_and_readd():
            original = monitor.config.model_copy(deep=True)
            empty = original.model_copy(deep=True)
            getattr(empty, f"{prefix}_monitor_mapping").clear()
            getattr(empty, f"{prefix}_monitor_user_mapping").clear()
            with patch.object(
                module.Config, "from_service", side_effect=[empty, original]
            ):
                await monitor.reload_config()
                await monitor.reload_config()

        return (
            monitor,
            bot,
            deliver,
            pending,
            reload_targets,
            remove_and_readd,
            target_ids,
        )

    return make


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("official", [False, True])
async def test_monitor_reload_skips_removed_later_targets(
    monitor_target_reload, scope, official
):
    _, bot, deliver, pending, reload_targets, _, ids = monitor_target_reload(
        scope, official=official
    )
    accepted = []

    async def send(**kwargs):
        target = (
            kwargs["group_openid" if scope == "group" else "openid"]
            if official
            else str(kwargs[f"{scope if scope == 'group' else 'user'}_id"])
        )
        accepted.append(target)
        if len(accepted) == 1:
            await reload_targets([ids[0], ids[2], "added"])

    api = (
        (bot.send_to_group if scope == "group" else bot.send_to_c2c)
        if official
        else (bot.send_group_msg if scope == "group" else bot.send_private_msg)
    )
    api.side_effect = send
    assert await deliver()
    assert accepted == [ids[0]] * (3 if official else 1) + [ids[2]] * (
        3 if official else 1
    )
    saved = pending()
    assert saved is None or saved.groups == saved.users == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "user"])
async def test_monitor_reload_cancels_official_parts_and_resumes_kept_target(
    monitor_target_reload, scope
):
    _, bot, deliver, pending, reload_targets, _, ids = monitor_target_reload(scope)
    accepted = []
    failed_once = False

    async def send(**kwargs):
        nonlocal failed_once
        target = kwargs["group_openid" if scope == "group" else "openid"]
        part = kwargs["message"][0]
        if target == "kept" and part.type == "file_image" and not failed_once:
            failed_once = True
            raise RuntimeError("temporary failure")
        accepted.append((target, part.type))
        if accepted == [("current", "text")]:
            await reload_targets(["kept", "added"])

    api = bot.send_to_group if scope == "group" else bot.send_to_c2c
    api.side_effect = send
    assert not await deliver()
    assert accepted == [("current", "text"), ("kept", "text")]
    saved = pending()
    assert saved.groups == (["kept"] if scope == "group" else [])
    assert saved.users == (["kept"] if scope == "user" else [])
    starts = saved.group_starts if scope == "group" else saved.user_starts
    assert starts["kept"] == 1
    assert starts["current"] == 1
    assert await deliver()
    assert accepted == [
        ("current", "text"),
        ("kept", "text"),
        ("kept", "file_image"),
        ("kept", "text"),
    ]
    assert pending() is None or pending().groups == pending().users == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "user"])
async def test_monitor_remove_and_readd_stops_old_delivery(
    monitor_target_reload, scope
):
    _, bot, deliver, pending, _, remove_and_readd, _ = monitor_target_reload(scope)
    accepted = []

    async def send(**kwargs):
        accepted.append(kwargs["group_openid" if scope == "group" else "openid"])
        await remove_and_readd()

    api = bot.send_to_group if scope == "group" else bot.send_to_c2c
    api.side_effect = send
    result = await deliver()
    assert accepted == ["current"]
    assert not result
    assert pending() is None
