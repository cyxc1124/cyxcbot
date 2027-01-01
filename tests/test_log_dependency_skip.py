"""A skipped dependency must not render the event or exception arguments."""

from types import SimpleNamespace

import pytest
from nonebot import message
from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent
from nonebot.exception import SkippedException
from nonebot.log import default_filter, logger
from nonebot.matcher import Matcher
from test_log_inbound import inbound_policy as inbound_policy

from shared.logging import levels
from shared.logging.broadcast import web_broadcast_filter


@pytest.mark.parametrize("group", [False, True])
async def test_skipped_dependency_trace_excludes_event_values(
    inbound_policy, monkeypatch, group
):
    class TestMatcher(Matcher):
        handlers = []

    @TestMatcher.handle()
    async def group_only(event: GroupMessageEvent):
        raise SkippedException("skip-marker argument")

    @TestMatcher.handle()
    async def private_only(event: PrivateMessageEvent):
        raise SkippedException("skip-marker argument")

    monkeypatch.setattr(message, "matchers", {1: [TestMatcher]})
    for name in (
        "_event_preprocessors",
        "_event_postprocessors",
        "_run_preprocessors",
        "_run_postprocessors",
    ):
        monkeypatch.setattr(message, name, set())
    payload = dict(
        time=1,
        self_id=1,
        user_id=2,
        message_id=10,
        font=0,
        post_type="message",
        message_type="group" if group else "private",
        sub_type="normal" if group else "friend",
        message="skip-marker text",
        raw_message="skip-marker raw",
        sender={"user_id": 2, "nickname": "skip-marker nickname"},
        reply=dict(
            time=1,
            message_type="group",
            message_id=11,
            real_id=11,
            sender={"user_id": 3},
            message="skip-marker quoted",
        ),
    )
    event = (
        GroupMessageEvent(**payload, group_id=4)
        if group
        else PrivateMessageEvent(**payload)
    )
    terminal, disk, web = [], [], []
    monkeypatch.setattr(levels, "_file_level_no", 5)
    handlers = [
        logger.add(terminal.append, level=0, filter=default_filter, colorize=True),
        logger.add(disk.append, level=0, filter=levels.file_log_filter),
        logger.add(web.append, level="DEBUG", filter=web_broadcast_filter),
    ]
    try:
        with logger.contextualize(nonebot_log_level="TRACE"):
            await message.handle_event(
                SimpleNamespace(type="OneBot V11", self_id="1"), event
            )
            logger.trace("business skipped due to [unrelated]")
    finally:
        for handler in handlers:
            logger.remove(handler)
    for lines in (terminal, disk, web):
        assert "skip-marker" not in "".join(lines)
    for lines in (terminal, disk):
        reasons = [
            m.record["message"]
            for m in lines
            if m.record["function"] == "_handle_skipped"
            and m.record["level"].name == "TRACE"
        ]
        wrong = "private_only" if group else "group_only"
        matched = "group_only" if group else "private_only"
        assert len(reasons) == 2
        assert any(wrong in reason and "TypeMisMatch" in reason for reason in reasons)
        assert any(
            matched in reason and "SkippedException" in reason for reason in reasons
        )
        assert "business skipped due to [unrelated]" in "".join(lines)
    assert "TypeMisMatch" not in "".join(web)
