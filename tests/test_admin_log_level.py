"""The Web Admin accepts every configured Loguru level, including SUCCESS."""

import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import MagicMock

import nonebot
import pytest
import uvicorn
from nonebot.log import logger

from shared.logging.levels import LogLevel


@pytest.mark.parametrize("level", get_args(LogLevel))
async def test_uvicorn_accepts_project_levels(level, monkeypatch):
    driver = MagicMock()
    driver.on_startup = driver.on_shutdown = lambda func: func
    monkeypatch.setattr(nonebot, "get_driver", lambda: driver)
    spec = importlib.util.spec_from_file_location(
        "test_admin_startup", Path(__file__).resolve().parents[1] / "admin/startup.py"
    )
    startup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(startup)
    monkeypatch.setenv("WEB_ADMIN_ENABLED", "true")
    monkeypatch.setenv("LOG_LEVEL", level)
    monkeypatch.setitem(
        sys.modules, "admin.app", SimpleNamespace(create_app=MagicMock())
    )
    configs = []

    def server(config):
        configs.append(config)
        return MagicMock()

    monkeypatch.setattr(uvicorn, "Server", server)
    monkeypatch.setattr(startup, "asyncio", MagicMock())
    monkeypatch.setattr("shared.logging.broadcast.bridge_uvicorn_loggers", MagicMock())
    # Config applies the numeric threshold to global loggers. Restore them on exit.
    for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        target = logging.getLogger(name)
        monkeypatch.setattr(target, "level", target.level)
        monkeypatch.setattr(target, "handlers", list(target.handlers))
        monkeypatch.setattr(target, "propagate", target.propagate)
    await startup.start_web_admin_server()
    assert len(configs) == 1
    assert configs[0].log_level == logger.level(level).no
    assert configs[0].access_log is False
    assert configs[0].log_config is None
