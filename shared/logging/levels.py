"""Independent, hot-reloadable terminal and file log thresholds."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, cast, get_args

from nonebot.log import logger

if TYPE_CHECKING:
    from loguru import Record
    from sqlalchemy import Connection

    from shared.config.types import AppConfigSnapshot

LogLevel = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]

_file_level_no = 20


def normalize_log_level(value: str, default: LogLevel = "INFO") -> LogLevel:
    level = value.strip().upper()
    return cast(LogLevel, level) if level in get_args(LogLevel) else default


def default_log_levels() -> tuple[LogLevel, LogLevel]:
    terminal = normalize_log_level(os.getenv("LOG_LEVEL", "INFO"))
    file = normalize_log_level(os.getenv("LOG_FILE_LEVEL", ""), terminal)
    return terminal, file


def resolve_log_levels(saved: Mapping[str, str]) -> tuple[LogLevel, LogLevel]:
    terminal, file = default_log_levels()
    return (
        normalize_log_level(saved.get("log_level", ""), terminal),
        normalize_log_level(saved.get("log_file_level", ""), file),
    )


def read_startup_levels(conn: Connection) -> tuple[LogLevel, LogLevel]:
    """Use the pre-migration connection without importing ORM models before init."""
    from sqlalchemy import column, inspect, select, table
    from sqlalchemy.exc import SQLAlchemyError

    settings = table("shared_db_systemsetting", column("key"), column("value"))
    try:
        # Isolate read failures so the repair transaction can still run.
        with conn.begin_nested():
            if not inspect(conn).has_table(settings.name):
                return default_log_levels()
            query = select(settings.c.key, settings.c.value).where(
                settings.c.key.in_(("log_level", "log_file_level"))
            )
            saved = {k: v for k, v in conn.execute(query) if isinstance(v, str)}
    except SQLAlchemyError as exc:
        logger.warning("读取启动日志级别失败（{}），暂用环境默认值", type(exc).__name__)
        return default_log_levels()
    return resolve_log_levels(saved)


def set_file_log_level(level: LogLevel) -> None:
    global _file_level_no
    _file_level_no = logger.level(level).no


def file_log_filter(record: Record) -> bool:
    return (
        record["level"].no >= _file_level_no
        and record["extra"].get("_sink_diagnostic") != "文件"
    )


async def on_config_reload(snapshot: AppConfigSnapshot) -> None:
    set_file_log_level(snapshot.log_file_level)
    # NoneBot's stdout filter reads this extra; Web and file sinks ignore it.
    logger.configure(extra={"nonebot_log_level": snapshot.log_level})
