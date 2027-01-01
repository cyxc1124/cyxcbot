"""Verify safe protocol diagnostics at direct and queued delivery boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.log import logger
from sqlalchemy import select
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_legacy_time import plugin as plugin
from test_push_transport import _dispatch_text
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushDeliveryRecord
from shared.logging.broadcast import LogEntry
from shared.notify.delivery import send_pending_target

_MARKER = "private-receipt-marker"


@pytest.fixture
def messages():
    lines = []
    sink = logger.add(lines.append, level="WARNING", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(lines)
    assert all(
        _MARKER not in LogEntry.from_loguru_record(line.record).message
        for line in lines
    )


def _failed(*, ambiguous=False):
    data = {"echo": _MARKER}
    if ambiguous:
        data["message_id"] = 77
    return ActionFailed(
        status="failed", retcode=100, data=data, message=_MARKER, wording=_MARKER
    )


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_queue_stores_only_safe_error_and_preserves_receipt(
    dispatcher_env, monkeypatch, messages, scope, ambiguous
):
    _, dispatcher, *_ = dispatcher_env
    post = AsyncMock(side_effect=_failed(ambiguous=ambiguous))
    bot = SimpleNamespace(self_id="1", send_group_msg=post, send_private_msg=post)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    target = await _dispatch_text(dispatcher_env, scope, "10001")
    post.assert_awaited_once()
    assert target.status == ("uncertain" if ambiguous else "failed")
    assert target.part_progress == 0
    assert target.last_error and _MARKER not in target.last_error
    async with dispatcher.session() as db:
        audit = await db.scalar(select(PushDeliveryRecord))
        assert _MARKER not in str(audit.reason)
        assert await db.scalar(select(PushAttempt.status)) == (
            "unknown" if ambiguous else "rejected"
        )
    if not ambiguous:
        assert "retcode=100" in target.last_error
    assert sum("retcode=100" in line.record["message"] for line in messages) == 1


async def test_direct_onebot_failure_and_next_recipient(plugin, monkeypatch, messages):
    sender = plugin("dynamic_monitor", "sender").DynamicSender()
    post = AsyncMock(side_effect=[_failed(), {"message_id": 12}])
    bot = SimpleNamespace(self_id="1", send_group_msg=post)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    failed, sent = (
        await sender.send_to_groups(Message("body"), ["1001", "1002"])
    ).targets
    assert not failed.success and failed.error == "ActionFailed retcode=100"
    assert failed.outcome is None
    assert sent.success and post.await_count == 2


@pytest.mark.parametrize("source", ["dynamic", "x"])
async def test_direct_qq_reauth_failure_omits_response(qq, messages, source, plugin):
    _, bots, _, posts, replies = qq
    bots.pop()
    replies.extend([(401, {"code": 40054016, "message": _MARKER, "data": _MARKER})] * 2)

    async def submit(**kwargs):
        await outbound.send_group(
            "OPENID_A",
            Message("body"),
            can_send=outbound.RequireReceipt(None),
            **kwargs,
        )

    if source == "x":
        sender = plugin("x_monitor", "sender").XSender()
        result = await sender._send_group_batches(
            "OPENID_A", [Message("body")], can_send=outbound.RequireReceipt(None)
        )
        assert result.error.startswith("resume_from:0:")
    else:
        result = await send_pending_target(
            "group", "OPENID_A", submit, journal=None, on_part_sent=None
        )
    assert len(posts) == 2 and result.outcome is None
    assert (
        "401" in result.error
        and "40054016" in result.error
        and _MARKER not in result.error
    )


@pytest.mark.parametrize("scope", ["group", "user"])
async def test_x_keeps_confirmed_offset_without_failed_response(
    plugin, monkeypatch, messages, scope
):
    sender = plugin("x_monitor", "sender")
    gateway = sender.XSender()
    post = AsyncMock(side_effect=[None, _failed(), None])
    monkeypatch.setattr(sender, "send_group" if scope == "group" else "send_user", post)
    deliver = getattr(gateway, f"_send_{scope}_batches")
    batches = [Message("first"), Message("second")]
    failed = await deliver("10001", batches)
    assert failed.error == "resume_from:1:ActionFailed retcode=100"
    sent = await deliver("10001", batches, start=1)
    assert sent.success
    assert [call.args[1].extract_plain_text() for call in post.await_args_list] == [
        "first",
        "second",
        "second",
    ]


async def test_uncertain_direct_receipt_preserves_stop_marker(messages):
    async def submit(**kwargs):
        try:
            raise _failed(ambiguous=True)
        except ActionFailed as exc:
            raise outbound.OneBotDeliveryUncertainError() from exc

    result = await send_pending_target(
        "group", "10001", submit, journal=None, on_part_sent=None
    )
    assert result.outcome == "uncertain"
    assert result.error == outbound.OneBotDeliveryUncertainError.message
    assert len(messages) == 1 and messages[0].record["level"].name == "WARNING"
