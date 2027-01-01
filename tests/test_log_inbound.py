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
from uvicorn.protocols.utils import get_path_with_query_string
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
    for name in (
        "websockets.client",
        "websockets.server",
        "uvicorn.error",
        "uvicorn.asgi",
    ):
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


@pytest.mark.parametrize("name", ["uvicorn.error", "websockets.server"])
def test_websocket_handshake_error_omits_header_value(
    inbound_policy, monkeypatch, caplog, name
):
    source = logging.getLogger(name)
    monkeypatch.setattr(source, "handlers", [LoguruHandler()])
    monkeypatch.setattr(source, "propagate", False)
    caplog.set_level(logging.DEBUG, logger=name)
    output = []
    handler = logger.add(output.append, level=0, diagnose=False)
    try:
        request = ClientProtocol(parse_uri("ws://example.invalid/")).connect()
        del request.headers["Sec-WebSocket-Key"]
        request.headers["Sec-WebSocket-Key"] = "sample-invalid-header"
        response = ServerProtocol(logger=source).accept(request)
        assert response.status_code == 400
        source.error("service failure", exc_info=ValueError("unrelated"))
    finally:
        logger.remove(handler)
    lines = "".join(output)
    assert "sample-invalid-header" not in lines
    assert "! invalid handshake (InvalidHeaderValue)" in lines
    assert "ValueError: unrelated" in lines


@pytest.mark.parametrize("adapter", ["OneBot V11", "QQ"])
def test_forward_ws_connection_omits_url_and_exception_input(inbound_policy, adapter):
    output = []
    handler = logger.add(output.append, level=0, colorize=True)
    url = "wss://example.invalid/ws?token=sample-query"
    log = logger_wrapper(adapter)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            log("DEBUG", f"WebSocket Connection to {url} established")
            log(
                "ERROR",
                f"Error while setup websocket to {url}. Trying to reconnect...",
                ValueError(url),
            )
            if adapter == "OneBot V11":
                log(
                    "ERROR",
                    f"Bad url {url} in onebot forward websocket config",
                    ValueError(url),
                )
    finally:
        logger.remove(handler)
    assert "sample-query" not in "".join(output)
    assert (
        output[0].record["message"] == f"{adapter} | WebSocket Connection established"
    )
    assert (
        output[1].record["message"]
        == f"{adapter} | Error while setup websocket (ValueError)"
    )


def test_reverse_ws_logs_keep_path_and_status_but_not_query(
    inbound_policy, monkeypatch, caplog
):
    output = []
    handler = logger.add(output.append, level=0)
    scope = {
        "type": "websocket",
        "path": "/onebot/v11/ws",
        "raw_path": b"/onebot/v11/ws",
        "query_string": b"token=sample-query",
    }
    path = get_path_with_query_string(scope)
    try:
        for name in ("uvicorn.error", "uvicorn.asgi"):
            source = logging.getLogger(name)
            monkeypatch.setattr(source, "handlers", [LoguruHandler()])
            monkeypatch.setattr(source, "propagate", False)
            caplog.set_level(5, logger=name)
        service = logging.getLogger("uvicorn.error")
        service.info('%s - "WebSocket %s" [accepted]', "client", path)
        service.info('%s - "WebSocket %s" 403', "client", path)
        service.info('%s - "WebSocket %s" %d', "client", path, 400)
        logging.getLogger("uvicorn.asgi").log(
            5, "%s [%d] Started scope=%s", "ASGI", 1, scope
        )
        service.info("service %s", "status?unchanged")
    finally:
        logger.remove(handler)
    lines = "".join(output)
    assert "sample-query" not in lines
    assert scope["query_string"] == b"token=sample-query"
    for status in ("[accepted]", "403", "400"):
        assert f'client - "WebSocket /onebot/v11/ws" {status}' in lines
    assert "ASGI [1] Started scope=" in lines
    assert "service status?unchanged" in lines
