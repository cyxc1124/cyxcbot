"""Lifespan errors are plain strings in Uvicorn even when Starlette catches exceptions."""

import logging
from contextlib import asynccontextmanager

import pytest
from nonebot.log import LoguruHandler, logger
from starlette.applications import Starlette
from uvicorn import Config
from uvicorn.lifespan.on import LifespanOn

from shared.logging.broadcast import LogEntry, web_broadcast_filter
from shared.logging.inbound import install_inbound_log_policy


@pytest.fixture
def records(monkeypatch, caplog):
    monkeypatch.setattr(logger._core, "patcher", None)
    for name in (
        "websockets.client",
        "websockets.server",
        "uvicorn.error",
        "uvicorn.asgi",
    ):
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    install_inbound_log_policy()
    service = logging.getLogger("uvicorn.error")
    caplog.set_level(logging.DEBUG, logger=service.name)
    monkeypatch.setattr(service, "handlers", [LoguruHandler()])
    monkeypatch.setattr(service, "propagate", False)
    output = []
    handler = logger.add(
        output.append, level="DEBUG", filter=web_broadcast_filter, diagnose=False
    )
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield output
    finally:
        logger.remove(handler)


@pytest.mark.parametrize("phase", ["启动", "关停"])
async def test_asgi_lifespan_omits_preformatted_traceback(records, phase):
    def fail():
        try:
            raise ValueError("private-marker")
        except ValueError as exc:
            raise RuntimeError(
                "private-marker\nTraceback (most recent call last):"
            ) from exc

    @asynccontextmanager
    async def lifespan(_app):
        if phase == "启动":
            fail()
        yield
        fail()

    server = LifespanOn(Config(Starlette(lifespan=lifespan), log_config=None))
    await server.startup()
    if phase == "关停":
        await server.shutdown()
    assert server.should_exit
    assert "private-marker" not in "".join(records)
    web = [LogEntry.from_loguru_record(row.record) for row in records]
    assert not any(
        "Traceback" in entry.message or __file__ in entry.message for entry in web
    )
    (summary,) = [entry for entry in web if "RuntimeError" in entry.message]
    assert summary.level == "ERROR"
    assert phase in summary.message and "test_log_asgi_lifespan.py:" in summary.message
    assert all(row.record["exception"] is None for row in records)


async def test_plain_lifespan_message_hidden_but_service_diagnostics_visible(records):
    server = LifespanOn(Config(Starlette(), log_config=None))
    await server.send({"type": "lifespan.startup.failed", "message": "private-marker"})
    server.logger.error("normal service %s", "diagnostic")
    server.logger.debug("service debug")
    assert "private-marker" not in "".join(records)
    assert "normal service diagnostic" in "".join(records)
    assert "service debug" in "".join(records)
