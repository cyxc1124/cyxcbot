"""Readiness, shutdown and logging of the embedded Web Admin server."""

import asyncio
import importlib.util
import logging
import signal
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock

import httpx
import nonebot
import pytest
from fastapi import FastAPI
from nonebot.internal.driver._lifespan import Lifespan

from shared.logging.levels import LogLevel


@pytest.fixture
def startup(monkeypatch):
    lifespan = Lifespan()
    driver = SimpleNamespace(
        _lifespan=lifespan,
        on_startup=lambda func: func,
        on_shutdown=lifespan.on_shutdown,
    )
    monkeypatch.setattr(nonebot, "get_driver", lambda: driver)
    spec = importlib.util.spec_from_file_location(
        "test_admin_startup", Path(__file__).resolve().parents[1] / "admin/startup.py"
    )
    startup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(startup)
    monkeypatch.setenv("WEB_ADMIN_ENABLED", "true")
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "0")
    monkeypatch.setattr(startup, "logger", MagicMock())
    monkeypatch.setitem(sys.modules, "admin.app", SimpleNamespace(create_app=FastAPI))
    monkeypatch.setattr("shared.logging.broadcast.bridge_uvicorn_loggers", MagicMock())
    # Config applies the numeric threshold to global loggers. Restore them on exit.
    for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        target = logging.getLogger(name)
        monkeypatch.setattr(target, "level", target.level)
        monkeypatch.setattr(target, "handlers", list(target.handlers))
        monkeypatch.setattr(target, "propagate", target.propagate)
    return startup


@pytest.mark.parametrize("level", get_args(LogLevel))
async def test_uvicorn_accepts_project_levels(level, startup, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", level)
    monkeypatch.setattr(startup._WebAdminServer, "serve", AsyncMock())
    await startup.start_web_admin_server()
    server, task = startup._web_admin
    await task
    assert server.config.log_level == logging.DEBUG
    assert server.config.access_log is False
    assert server.config.log_config is None


async def test_web_admin_announces_bound_socket_and_shuts_down(startup, monkeypatch):
    entering, proceed, ready, closed = (asyncio.Event() for _ in range(4))

    @asynccontextmanager
    async def lifespan(app):
        entering.set()
        await proceed.wait()
        yield
        closed.set()

    app = FastAPI(lifespan=lifespan)
    monkeypatch.setattr(sys.modules["admin.app"], "create_app", lambda: app)
    startup.logger.info.side_effect = lambda *args: ready.set()
    original = signal.getsignal(signal.SIGINT)
    await startup.start_web_admin_server()
    server, task = startup._web_admin
    try:
        await asyncio.wait_for(entering.wait(), 5)
        assert not server.started and not task.done()
        startup.logger.info.assert_not_called()
        assert signal.getsignal(signal.SIGINT) == original
        proceed.set()
        await asyncio.wait_for(ready.wait(), 5)
        listener = server.servers[0]
        port = listener.sockets[0].getsockname()[1]
        assert server.started and listener.is_serving()
        startup.logger.info.assert_called_once_with(
            "Web Admin API 已启动: http://{}:{}", "127.0.0.1", port
        )
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{port}/openapi.json")
            assert response.status_code == 200
    finally:
        proceed.set()
        await asyncio.wait_for(startup.stop_web_admin_server(), 5)
    assert task.done() and not listener.is_serving() and closed.is_set()
    assert startup._web_admin is None
    startup.logger.error.assert_not_called()


@pytest.mark.parametrize("push_ready", [True, False])
async def test_web_admin_drains_before_config_closes(startup, monkeypatch, push_ready):
    ready, entered = asyncio.Event(), asyncio.Event()
    channels = MagicMock()
    dispatcher = AsyncMock()
    app = FastAPI()

    @app.post("/save")
    async def save():
        entered.set()
        # 让写请求跨过停止监听的时刻，再检查能否重载配置。
        while listener.is_serving():
            await asyncio.sleep(0.01)
        return {"reload_open": not channels.begin_shutdown.called}

    monkeypatch.setattr(sys.modules["admin.app"], "create_app", lambda: app)
    monkeypatch.setattr(
        "shared.monitor.system_metrics.stop_system_metrics_sampler", AsyncMock()
    )
    monkeypatch.setitem(
        sys.modules,
        "nonebot_plugin_apscheduler",
        SimpleNamespace(scheduler=MagicMock()),
    )
    startup.logger.info.side_effect = lambda *args: ready.set()
    async with asyncio.timeout(10), httpx.AsyncClient(trust_env=False) as client:
        async with startup.driver._lifespan:
            if push_ready:
                startup._register_push_shutdown_hook(
                    startup.driver, channels, dispatcher
                )
            await startup.start_web_admin_server()
            server, task = startup._web_admin
            await asyncio.wait_for(ready.wait(), 5)
            listener = server.servers[0]
            port = listener.sockets[0].getsockname()[1]
            request = asyncio.create_task(client.post(f"http://127.0.0.1:{port}/save"))
            await entered.wait()
        assert (await request).json() == {"reload_open": True}
        assert task.done() and startup._web_admin is None
        if push_ready:
            channels.begin_shutdown.assert_called_once()
            dispatcher.shutdown.assert_awaited_once()
        await startup.stop_web_admin_server()


async def test_busy_admin_port_does_not_exit_bot_or_announce_success(
    startup, monkeypatch
):
    with socket.socket() as owner:
        owner.bind(("127.0.0.1", 0))
        owner.listen()
        port = owner.getsockname()[1]
        monkeypatch.setenv("WEB_PORT", str(port))
        await startup.start_web_admin_server()
        server, task = startup._web_admin
        await asyncio.wait_for(task, 5)
    assert not server.started and startup._web_admin is None
    startup.logger.info.assert_not_called()
    startup.logger.error.assert_called_once()
    fmt, *args = startup.logger.error.call_args.args
    assert "启动失败" in fmt.format(*args) and str(port) in fmt.format(*args)
    await startup.stop_web_admin_server()


@pytest.mark.parametrize("error", [None, RuntimeError("sensitive-details")])
async def test_web_admin_consumes_early_return_or_exception(
    startup, monkeypatch, error
):
    monkeypatch.setattr(startup._WebAdminServer, "serve", AsyncMock(side_effect=error))
    await startup.start_web_admin_server()
    _, task = startup._web_admin
    await task
    startup.logger.info.assert_not_called()
    startup.logger.error.assert_called_once()
    fmt, *args = startup.logger.error.call_args.args
    assert "启动失败" in fmt.format(*args)
    assert "sensitive-details" not in fmt.format(*args)
    assert startup._web_admin is None


async def test_admin_loop_failure_releases_listener(startup, monkeypatch):
    monkeypatch.setattr(
        startup._WebAdminServer, "main_loop", AsyncMock(side_effect=RuntimeError)
    )
    await startup.start_web_admin_server()
    server, task = startup._web_admin
    await asyncio.wait_for(task, 5)
    assert server.started and not server.servers[0].is_serving()
    startup.logger.error.assert_called_once()
    assert startup._web_admin is None
