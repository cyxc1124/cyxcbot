"""X 直发的止发记录、群提醒及正文回执。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.drivers import Response
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_legacy_time import plugin as plugin
from test_push_protocol_boundary import _connect
from test_push_queue import isolated_push_db as isolated_push_db

from shared.adapter import outbound
from shared.notify.at_all import X_AT_ALL_FALLBACK
from shared.notify.x_delivery import (
    COMPLETED_TARGET,
    CONFIRMED_TARGET,
    REJECTED_TARGET,
    ROSTER_PREFIX,
    UNKNOWN_TARGET,
)


@pytest.mark.parametrize("kind", ["group", "user"])
async def test_readded_address_keeps_only_stop_decisions(
    isolated_push_db, plugin, monkeypatch, kind
):
    session, _ = isolated_push_db
    monitor = plugin("x_monitor", "x_monitor")
    module = plugin("x_monitor", "sender")
    monkeypatch.setattr(plugin("x_monitor"), "get_session", session)
    monkeypatch.setattr(module, "messaging_bots", lambda: [object()])
    posts = []

    async def post(address, message, **kwargs):
        posts.append(address)
        if address == "99":
            raise RuntimeError("temporary failure")

    monkeypatch.setattr(module, "send_group", post)
    monkeypatch.setattr(module, "send_user", post)
    tweet = SimpleNamespace(id="123", name="alice", media_items=[], media_urls=[])
    body = Message("caption")
    sender = module.XSender()
    sender.build_tweet_message = lambda _: body
    original = [
        ("01", CONFIRMED_TARGET),
        ("02", REJECTED_TARGET),
        ("03", UNKNOWN_TARGET - 1),
        ("04", 1),
        ("99", 0),
    ]

    def instance(targets):
        config = monitor.Config(
            x_monitor_mapping={"alice": targets if kind == "group" else []},
            x_monitor_user_mapping={"alice": targets if kind == "user" else []},
        )
        mod = monitor.XMonitor(config)
        mod.sender = sender
        return mod

    initial = instance([address for address, _ in original])
    initial._pending_tweet_delivery["alice"] = (
        tweet.id,
        ROSTER_PREFIX + sender.plan_fingerprint(body),
        original if kind == "group" else [],
        original if kind == "user" else [],
    )
    await initial._persist_state("alice")
    for targets in (["99"], ["01", "1", "2", "3", "4", "5", "99"]):
        mod = instance(targets)
        await mod._load_persisted_states()
        assert not await mod._send_tweet_notification("alice", tweet)
        stopped = dict(
            mod._pending_tweet_delivery["alice"][2 if kind == "group" else 3]
        )
        assert stopped["1"] == COMPLETED_TARGET
        assert stopped["2"] == REJECTED_TARGET
        assert stopped["3"] == UNKNOWN_TARGET
    assert posts == ["99", "4", "5", "99"]


@pytest.mark.parametrize(
    "kind,prefix", [("group", True), ("group", False), ("user", False)]
)
@pytest.mark.parametrize("caption", ["", "caption ", f"{X_AT_ALL_FALLBACK} "])
async def test_url_removal_requires_actual_body(
    dispatcher_env, plugin, monkeypatch, kind, prefix, caption
):
    submitted = []
    url = "https://x.invalid/alice/status/123"
    body = Message(caption + url)

    def respond(request):
        submitted.append(request.json["content"])
        if url in submitted[-1]:
            return Response(400, content=b'{"code":40054010}')
        return Response(200, content=b'{"id":"ok"}')

    bot, _ = _connect(dispatcher_env, monkeypatch, respond, body)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    sender = plugin("x_monitor", "sender")
    monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
    checkpoint = AsyncMock()
    target = "OPENID_A"
    result = await sender.XSender().send_message(
        body,
        [target] if kind == "group" else [],
        [target] if kind == "user" else [],
        at_all_enabled=prefix,
        on_progress=checkpoint,
    )
    reminder = f"{X_AT_ALL_FALLBACK} " if prefix else ""
    expected = [reminder + caption + url]
    if caption:
        expected.append(reminder + caption.strip())
    assert submitted == expected
    assert result.all_succeeded is bool(caption)
    checkpoint.assert_awaited_once_with(
        kind, target, CONFIRMED_TARGET if caption else REJECTED_TARGET
    )


async def test_onebot_resumes_after_reminder_without_role_lookup(plugin, monkeypatch):
    bot = SimpleNamespace(
        self_id="7",
        get_group_member_info=AsyncMock(return_value={"role": "admin"}),
        send_group_msg=AsyncMock(return_value={"message_id": 1}),
    )
    sender = plugin("x_monitor", "sender")
    monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
    monkeypatch.setattr(sender, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    result = await sender.XSender().send_to_groups(
        Message("caption"), ["1001"], at_all_enabled=True, start_by_target={"1001": 1}
    )
    assert result.all_succeeded
    bot.get_group_member_info.assert_not_awaited()
    bot.send_group_msg.assert_awaited_once_with(
        group_id=1001, message=Message("caption")
    )
