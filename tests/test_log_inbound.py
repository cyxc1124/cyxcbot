"""Exercise the framework's real event and matcher logs without starting a bot."""

import logging
from types import SimpleNamespace

import pytest
from nonebot import message
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.log import LoguruHandler, default_filter, logger
from nonebot.matcher import Matcher
from nonebot.utils import logger_wrapper
from websockets.client import ClientProtocol
from websockets.server import ServerProtocol
from websockets.uri import parse_uri

from shared.config.types import AppConfigSnapshot
from shared.logging import levels
from shared.logging.broadcast import web_broadcast_filter
from shared.logging.inbound import install_inbound_log_policy, is_matcher_dispatch


@pytest.fixture
def inbound_policy(monkeypatch):
    def previous(record):
        record["name"] = record["name"].split(".", 1)[0]

    monkeypatch.setattr(logger._core, "patcher", previous)
    monkeypatch.setattr(logger._core, "extra", {})
    for name in ("websockets.client", "websockets.server", "uvicorn.error"):
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    install_inbound_log_policy()


@pytest.mark.parametrize(("terminal", "file"), [("INFO", "TRACE"), ("DEBUG", "INFO")])
async def test_inbound_noise_and_channel_levels(
    inbound_policy, monkeypatch, terminal, file
):
    monkeypatch.setattr(message, "matchers", {1: [Matcher]})
    for name in (
        "_event_preprocessors",
        "_event_postprocessors",
        "_run_preprocessors",
        "_run_postprocessors",
    ):
        monkeypatch.setattr(message, name, set())
    text = "sample-private-message"
    event = SimpleNamespace(
        get_type=lambda: "message",
        get_message=lambda: Message(text),
        get_log_string=lambda: f"[message.private]: {text}",
        raw_message=text,
    )
    bot = SimpleNamespace(type="OneBot V11", self_id="1")

    monkeypatch.setattr(levels, "_file_level_no", 20)
    stdout, disk, web = [], [], []
    handlers = [
        logger.add(stdout.append, level=0, filter=default_filter, colorize=True),
        logger.add(disk.append, level=0, filter=levels.file_log_filter),
        logger.add(web.append, level="DEBUG", filter=web_broadcast_filter),
    ]
    try:
        await levels.on_config_reload(
            AppConfigSnapshot(log_level=terminal, log_file_level=file)
        )
        await message.handle_event(bot, event)
        logger_wrapper("QQ")("TRACE", f"Received payload: {text}")
        logger.info("业务完成")
        logger.success("服务就绪")
    finally:
        for handler in handlers:
            logger.remove(handler)

    for output, show_dispatch in (
        (stdout, terminal == "DEBUG"),
        (disk, file == "TRACE"),
        (web, False),
    ):
        assert text not in "".join(output)
        dispatch = [
            item.record
            for item in output
            if is_matcher_dispatch(item.record["message"])
        ]
        assert len(dispatch) == (2 if show_dispatch else 0)
        assert all(
            r["name"] == "nonebot" and r["level"].name == "DEBUG" for r in dispatch
        )
        operational = [
            (item.record["level"].name, item.record["message"])
            for item in output
            if item.record["level"].no >= 20
        ]
        assert operational == [("INFO", "业务完成"), ("SUCCESS", "服务就绪")]

    if file == "TRACE":
        assert "收到入站事件（已省略内容）" in "".join(disk)
        assert "QQ 收到事件（已省略内容）" in "".join(disk)


def test_adapter_failures_omit_data_and_validation_input(inbound_policy):
    text = "sample-invalid-event"
    output = []
    handler = logger.add(output.append, level=0, colorize=True)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            OneBotAdapter.json_to_event({"post_type": "message", "time": text})
            payload = SimpleNamespace(
                type="C2C_MESSAGE_CREATE", id="1", data={"content": text}
            )
            QQAdapter.dispatch_event(
                SimpleNamespace(payload_to_event=QQAdapter.payload_to_event),
                None,
                payload,
            )
            qq = logger_wrapper("QQ")
            qq("WARNING", f"Unknown payload from server: {text}")
            qq("ERROR", "Error while parsing data from webhook", ValueError(text))
            qq("ERROR", "Failed to verify signature", ValueError("unrelated"))
    finally:
        logger.remove(handler)
    lines = "".join(output)
    assert text not in lines
    assert "OneBot V11 | Failed to parse event. (ValidationError)" in lines
    assert "QQ | Failed to parse event (ValidationError)" in lines
    assert "QQ | Unknown payload from server" in lines
    assert "QQ | Error while parsing data from webhook (ValueError)" in lines
    assert output[-1].record["exception"].value.args == ("unrelated",)


def test_websocket_handshake_and_frames_not_logged(inbound_policy, monkeypatch, caplog):
    output = []
    handler = logger.add(output.append, level=0)
    try:
        for name in ("websockets.client", "uvicorn.error"):
            source = logging.getLogger(name)
            monkeypatch.setattr(source, "handlers", [LoguruHandler()])
            monkeypatch.setattr(source, "propagate", False)
            caplog.set_level(logging.DEBUG, logger=name)
        service = logging.getLogger("uvicorn.error")
        client = ClientProtocol(parse_uri("ws://example.invalid/"))
        server = ServerProtocol(logger=service)
        request = client.connect()
        request.headers["Authorization"] = "sample-header"
        client.send_request(request)
        server.receive_data(b"".join(client.data_to_send()))
        server.send_response(server.accept(server.events_received()[0]))
        client.receive_data(b"".join(server.data_to_send()))
        client.send_text(b"sample-frame")
        server.receive_data(b"".join(client.data_to_send()))
        service.debug("service debug")
        service.warning("service warning")
    finally:
        logger.remove(handler)
    lines = "".join(output)
    assert "sample-header" not in lines
    assert "sample-frame" not in lines
    assert "service debug" in lines and "service warning" in lines
