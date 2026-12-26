"""旧监控在 SDK 丢弃业务码前核对原始响应，只保存已确认的分段。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.drivers import Response
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_legacy_time import plugin as plugin
from test_push_protocol_boundary import _connect

from shared.adapter import outbound
from shared.adapter.qq_errors import QQDeliveryUncertainError, is_terminal_qq_error_text
from shared.notify.delivery import PendingDelivery


@pytest.mark.parametrize("source", ["dynamic", "live"])
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "status,body,outcome",
    [
        (200, b'{"id":"ok","code":0}', "sent"),
        (200, b"{}", "uncertain"),
        (200, b"", "uncertain"),
        (200, b'{"id":" "}', "uncertain"),
        (200, b'{"id":"ack","code":40034100}', "uncertain"),
        (200, b'{"id":"ack","code":40054013}', "uncertain"),
        (401, b'{"id":"ack","code":40034105}', "uncertain"),
        (503, b'{"code":40054013}', "uncertain"),
        (403, b'{"code":40054013}', "rejected"),
    ],
)
async def test_legacy_monitor_only_checkpoints_confirmed_parts(
    dispatcher_env, plugin, monkeypatch, source, scope, status, body, outcome
):
    message = (
        Message("first") + MessageSegment.image(b"photo") + MessageSegment.text("last")
    )
    posts = []
    progress = []

    def respond(request):
        if request.url.path.endswith("/files"):
            return Response(200, content=b'{"file_info":"photo","ttl":60}')
        posts.append(request.json["msg_seq"])
        if len(posts) == 2:
            return Response(status, content=body)
        return Response(200, content=b'{"id":"confirmed"}')

    async def checkpoint(kind, target, part):
        progress.append((kind, target, part))

    bot, _ = _connect(dispatcher_env, monkeypatch, respond, message, accounts=2)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    sender = plugin(f"{source}_monitor", "sender")
    groups, users = (["OPENID"], []) if scope == "group" else ([], ["OPENID"])
    kwargs = dict(on_part_sent=checkpoint)
    if scope == "group":
        kwargs["is_target_active"] = lambda *_: True
    if source == "dynamic":
        result = await sender.DynamicSender().send_message(
            message, groups, users, **kwargs
        )
    else:
        monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
        result = await sender.LiveNotificationSender().send_notification(
            "start",
            "name",
            None,
            groups,
            users,
            pending=PendingDelivery(message, groups, users),
            **kwargs,
        )

    (target,) = result.targets
    assert target.outcome == outcome
    assert target.success == (outcome == "sent")
    assert posts == ([1, 2, 3] if target.success else [1, 2])
    assert progress == [
        (scope, "OPENID", part) for part in ([1, 2, 3] if target.success else [1])
    ]
    if not target.success:
        assert is_terminal_qq_error_text(target.error)
        assert target.error.endswith(QQDeliveryUncertainError.message) == (
            outcome == "uncertain"
        )


@pytest.mark.parametrize(
    "receipt", [{}, {"id": "ack", "code": 40054010}, TimeoutError()]
)
async def test_legacy_custom_qq_unknown_never_falls_back(monkeypatch, receipt):
    send = AsyncMock(side_effect=[receipt, {"id": "retry"}])
    bot = SimpleNamespace(send_to_group=send)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot, bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_official_locks", {})
    progress = AsyncMock()
    with pytest.raises(QQDeliveryUncertainError):
        await outbound.send_group(
            "OPENID", Message("see https://example.invalid"), on_part_sent=progress
        )
    send.assert_awaited_once()
    progress.assert_not_awaited()
