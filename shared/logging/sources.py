"""Stable stdlib source thresholds, independent of the Loguru output levels."""

from __future__ import annotations

import logging
import os

import nonebot

# TRACE enables Uvicorn's ASGI message logger, including HTTP query strings.
UVICORN_LOG_LEVEL = logging.DEBUG


def _scheduler_detail(record: logging.LogRecord) -> bool:
    if record.levelno == logging.INFO:
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
    return True


def _client_details(record: logging.LogRecord) -> bool:
    # Some warnings include a proxy URL, invalid cookie name or handshake headers.
    if record.msg == "%s proxies %s are not supported, ignoring":
        record.msg, record.args = "Unsupported proxy scheme, ignoring", ()
    elif record.msg == "Can not load cookies: Illegal cookie name %r":
        record.msg, record.args = "Can not load cookies: Illegal cookie name", ()
    elif str(record.msg).startswith("%s: Client protocols %r"):
        record.msg, record.args = "No matching WebSocket protocol", ()
    if record.exc_info and record.exc_info[0]:
        record.msg = f"{record.getMessage()} ({record.exc_info[0].__name__})"
        record.args = ()
        record.exc_info = record.exc_text = None
    return True


def configure_logging() -> None:
    """Run after NoneBot ORM and before loading the scheduler plugin."""
    from nonebot_plugin_orm.config import plugin_config

    # ORM constructs engines on startup, merging each bind over the defaults.
    # Engine and pool echo can install stdout handlers outside our log pipeline.
    safe_options = {"echo": False, "echo_pool": False, "hide_parameters": True}
    plugin_config.sqlalchemy_engine_options.update(safe_options)
    for bind in plugin_config.sqlalchemy_binds.values():
        if isinstance(bind, dict):
            bind.update(safe_options)

    for name in (
        "httpx",
        "httpcore",
        "aiohttp",
        "playwright",
        "aiosqlite",
        "sqlalchemy",
        "alembic",
    ):
        logging.getLogger(name).setLevel(logging.WARNING)
    # ORM sets per-class thresholds from LOG_LEVEL when sqlalchemy_echo is enabled.
    # Propagated records bypass the level on the parent logger.
    for source in tuple(logging.root.manager.loggerDict.values()):
        if isinstance(source, logging.Logger) and source.name.startswith("sqlalchemy."):
            source.setLevel(logging.WARNING)

    for name in (
        "aiohttp.client",
        "aiohttp.internal",
        "aiohttp.websocket",
        "playwright",
    ):
        logging.getLogger(name).addFilter(_client_details)

    # The plugin replaces its logger's level on import. Supply a default only
    # when neither the NoneBot settings files nor the process set an override.
    config = nonebot.get_driver().config
    if not hasattr(config, "apscheduler_log_level") and not any(
        key.lower() == "apscheduler_log_level" for key in os.environ
    ):
        config.apscheduler_log_level = logging.DEBUG
    for name in ("apscheduler.scheduler", "apscheduler.executors.default"):
        logging.getLogger(name).addFilter(_scheduler_detail)
