"""An official QQ refusal is logged once, at its protocol boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.drivers import Response
from nonebot.log import logger
from sqlalchemy import select
from test_plugin_message_logging import _plugin
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_transport_gateway import qq as qq
from test_video_query_reply_budget import _official_event, _video
from test_video_query_reply_budget import pipeline as pipeline

from shared.adapter import outbound
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    is_terminal_qq_error_text,
    note_qq_api_error,
)
from shared.config.command_aliases import default_config
from shared.db.models import PushAttempt, PushDeliveryRecord, PushTargetClock
from shared.notify.delivery import send_pending_target


class Refused(Exception):
    code = 40054013
    status_code = 403
    message = "private-platform-text"


@pytest.fixture
def records():
    lines = []
    sink = logger.add(lines.append, level="INFO", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert "private-platform-text" not in "".join(lines)


def _assert_refusal(records):
    notes = [
        line.record for line in records if "官方消息未发出" in line.record["message"]
    ]
    assert len(notes) == 1
    assert "用户拒收消息（40054013）" in notes[0]["message"]
    assert notes[0]["level"].name == "INFO"
    assert all(line.record["exception"] is None for line in records)


def test_logged_error_uses_only_known_reason(records):
    error = note_qq_api_error(Refused(), target="target")
    assert note_qq_api_error(error, target="target") is error
    assert str(error) == "40054013 用户拒收消息"
    assert error.api_message == "用户拒收消息"
    assert is_terminal_qq_error_text(str(error))
    legacy = LoggedQQApiError(40034105, "private-platform-text", status_code=429)
    assert "private-platform-text" not in repr(legacy)
    assert not is_terminal_qq_error_text(str(legacy))
    assert note_qq_api_error(RuntimeError(), target="target") is None
    _assert_refusal(records)


@pytest.mark.parametrize("unknown", [False, True])
async def test_status_reply_failure_never_retries_as_computation_error(
    pipeline, records, monkeypatch, unknown
):
    status = _plugin("status_check", monkeypatch).status_checker

    _, bot, api, _ = pipeline
    api.side_effect = RuntimeError("private-platform-text") if unknown else Refused()
    monkeypatch.setattr(status, "match_plain", lambda *a, **kw: True)
    monkeypatch.setattr(status, "command_aliases_for_event", AsyncMock())
    monkeypatch.setattr(status, "check_status_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(status, "get_bot_status", AsyncMock(return_value="status ok"))
    await status.handle_status_command(bot, _official_event())
    api.assert_awaited_once()
    assert "获取机器人状态失败" not in "".join(records)
    if unknown:
        assert "回复机器人状态失败" in "".join(records)
    else:
        _assert_refusal(records)


@pytest.mark.parametrize("cover", [False, True])
async def test_video_refusal_stops_remaining_replies(pipeline, records, cover):
    plugin, bot, api, set_results = pipeline
    set_results({"1": [_video(1)], "2": [_video(2)]})
    api.side_effect = [None, Refused()] if cover else Refused()
    await plugin.handle_video_commands(bot, _official_event())
    assert [call.kwargs["msg_seq"] for call in api.await_args_list] == (
        [1, 2] if cover else [1]
    )
    assert "汇总已回复" not in "".join(records)
    _assert_refusal(records)


@pytest.mark.parametrize("command", ["最新动态", "置顶动态"])
async def test_dynamic_refusal_stops_next_uid_and_error_reply(
    pipeline, records, monkeypatch, command
):
    _, bot, api, _ = pipeline
    plugin = _plugin("dynamic_monitor", monkeypatch)
    monkeypatch.setattr(plugin, "logger", logger)
    monkeypatch.setattr(plugin, "plaintext_of", lambda _: command)
    monkeypatch.setattr(
        plugin, "command_aliases_for_event", AsyncMock(return_value=default_config())
    )
    config = MagicMock()
    config.get_uids_by_group_id.return_value = ["1", "2"]
    monkeypatch.setattr(plugin.Config, "from_service", lambda: config)
    fetch = AsyncMock(return_value=Message("dynamic"))
    monkeypatch.setattr(
        plugin.dynamic_monitor,
        "dynamic_monitor_instance",
        SimpleNamespace(get_latest_dynamic=fetch, get_pinned_dynamic=fetch),
    )
    api.side_effect = Refused()
    await plugin.handle_dynamic_commands(bot, _official_event())
    fetch.assert_awaited_once_with("1")
    api.assert_awaited_once()
    _assert_refusal(records)


async def test_live_query_stops_if_preliminary_reply_refused(
    pipeline, records, monkeypatch
):
    _, bot, api, _ = pipeline
    plugin = _plugin("live_monitor", monkeypatch)
    monkeypatch.setattr(plugin, "command_aliases_for_event", AsyncMock())
    monkeypatch.setattr(plugin, "match_command_arg", lambda *a, **kw: "42")
    monitor = AsyncMock()
    monkeypatch.setattr(plugin.live_monitor_mod, "live_monitor_instance", monitor)
    api.side_effect = Refused()
    await plugin.handle_live_status(bot, _official_event())
    monitor.check_room_now.assert_not_awaited()
    api.assert_awaited_once()
    _assert_refusal(records)


async def test_extract_does_not_report_refused_reply_as_sent(
    pipeline, records, monkeypatch
):
    _, bot, api, _ = pipeline
    extract = _plugin("dynamic_monitor", monkeypatch).dynamic_extract
    api.side_effect = Refused()
    assert not await extract._send_reply(bot, _official_event(), "extract")
    api.assert_awaited_once()
    _assert_refusal(records)


async def test_direct_delivery_refusal_keeps_terminal_result(monkeypatch, records):
    post = AsyncMock(side_effect=Refused())
    monkeypatch.setattr(
        outbound, "iter_official_bots", lambda: [SimpleNamespace(send_to_group=post)]
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def submit(**kwargs):
        await outbound.send_group("OPENID_B", Message("body"), **kwargs)

    result = await send_pending_target(
        "group", "OPENID_B", submit, journal=None, on_part_sent=None
    )
    post.assert_awaited_once()
    assert result.outcome == "rejected"
    assert result.error == "40054013 用户拒收消息"
    _assert_refusal(records)


async def test_queue_refusal_still_settles_and_charges_once(
    dispatcher_env, monkeypatch, records
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def refuse(request):
        posts.append(request.url.path)
        return Response(
            403, content=b'{"code":40054013,"message":"private-platform-text"}'
        )

    _connect(dispatcher_env, monkeypatch, refuse, Message("body"), accounts=2)
    item = (await store.enqueue(req())).item_id
    await clock.drive_until(dispatcher.release_items([item], wait_for_completion=True))
    target = (await store.get_item(item)).targets[0]
    assert target.status == "rejected" and target.part_progress == 0
    assert not (await dispatcher.release_items([item])).accepted_ids
    assert posts == ["/v2/groups/OPENID_B/messages"]
    async with dispatcher.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == ["rejected"]
        assert await db.scalar(select(PushDeliveryRecord.target_rejected)) == 1
        assert await db.scalar(select(PushTargetClock.last_sent_at))
    _assert_refusal(records)


async def test_empty_live_list_refusal_does_not_send_empty_summary(
    pipeline, records, monkeypatch
):
    _, bot, api, _ = pipeline
    plugin = _plugin("live_monitor", monkeypatch)
    monkeypatch.setattr(plugin, "command_aliases_for_event", AsyncMock())
    monkeypatch.setattr(plugin, "match_plain", lambda *a, **kwargs: True)
    monkeypatch.setattr(
        plugin.Config, "from_service", lambda: SimpleNamespace(live_monitor_mapping={})
    )
    api.side_effect = Refused()
    await plugin.handle_list_monitor(bot, _official_event())
    api.assert_awaited_once()
    _assert_refusal(records)


@pytest.mark.parametrize("status,code", [(429, 40034100), (401, 40054016)])
async def test_managed_http_errors_preserve_retry_identity(qq, records, status, code):
    guard, bots, _, posts, replies = qq
    bots.pop()
    attempts = 2 if status == 401 else 1
    replies.extend(
        [(status, {"code": code, "message": "private-platform-text"})] * attempts
    )
    with pytest.raises(LoggedQQApiError) as failure:
        await outbound.send_group("OPENID_A", Message("body"), can_send=guard)
    assert (failure.value.status_code, failure.value.code) == (status, code)
    assert not is_terminal_qq_error_text(str(failure.value))
    assert "private-platform-text" not in repr(failure.value)
    assert guard.retry_account == ("1" if status == 429 else None)
    assert guard.denied_accounts == ({"1"} if status == 401 else set())
    assert len(posts) == guard.handoffs == attempts
    assert not guard.in_flight


@pytest.mark.parametrize(
    "status,code", [(429, 40034100), (401, 40054016), (400, 999999)]
)
async def test_queue_http_errors_hide_sdk_payload(
    dispatcher_env, monkeypatch, records, status, code
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def refuse(request):
        posts.append(request.url.path)
        payload = {
            "code": code,
            "message": "private-platform-text",
            "data": {"detail": "private-platform-text"},
        }
        return Response(status, content=json.dumps(payload).encode())

    _connect(dispatcher_env, monkeypatch, refuse, Message("body"))
    item = (await store.enqueue(req())).item_id
    await clock.drive_until(dispatcher.release_items([item], wait_for_completion=True))
    target = (await store.get_item(item)).targets[0]
    assert target.status == "failed" and target.part_progress == 0
    attempts = 2 if status == 401 else 1
    assert len(posts) == attempts and target.in_flight_part is None
    async with dispatcher.session() as db:
        assert (
            list(await db.scalars(select(PushAttempt.status)))
            == ["rejected"] * attempts
        )
        audit = await db.scalar(select(PushDeliveryRecord))
        assert (audit.target_failed, audit.target_rejected) == (1, 0)
        assert await db.scalar(select(PushTargetClock.last_sent_at))
        assert "private-platform-text" not in f"{target.last_error} {audit.reason}"
    failures = [
        line.record
        for line in records
        if line.record["level"].no >= 30 and str(code) in line.record["message"]
    ]
    assert len(failures) == 1 and str(status) in failures[0]["message"]
    assert all(line.record["exception"] is None for line in records)
