"""Summarize startup imports without exposing plugin exception payloads."""

from __future__ import annotations

import pkgutil
from typing import TYPE_CHECKING

import nonebot
from nonebot.log import logger

if TYPE_CHECKING:
    from pathlib import Path

    from loguru import Record


def _safe_module(name: str) -> str:
    if len(name) <= 160 and all(part.isidentifier() for part in name.split(".")):
        return name
    return "未知模块"


def import_error_detail(exc: BaseException) -> str:
    name = type(exc).__name__
    detail = name if name.isidentifier() and len(name) <= 80 else "Exception"
    tb = exc.__traceback__
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        filename = tb.tb_frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
        if filename.endswith(".py") and filename[:-3].isidentifier():
            detail += f" {filename}:{tb.tb_lineno}"
    return detail


def sanitize_import_error(record: Record) -> None:
    # NoneBot 在管理器内记录异常并返回 None，调用方无法再捕获或脱敏。
    if (
        record["name"] == "nonebot.plugin.manager"
        and record["function"] == "load_plugin"
        and record["level"].name == "ERROR"
    ):
        name = record["message"].removeprefix('Failed to import "').removesuffix('"')
        message = f"插件导入失败 {_safe_module(name)}"
        if exc := record["exception"]:
            message += f"（{import_error_detail(exc.value)}）"
        record["message"] = message
        record["exception"] = None


def load_runtime_plugins(frozen_base: Path | None) -> None:
    """Load the built-in and discovered plugins, allowing partial startup."""
    loaded = {p.module_name for p in nonebot.load_builtin_plugins("echo")}
    directory = str(frozen_base / "plugins") if frozen_base else "plugins"
    modules = [
        f"plugins.{module.name}"
        for module in pkgutil.iter_modules([directory])
        if not module.name.startswith("_")
    ]
    if frozen_base:
        # PyInstaller 的绝对搜索路径会被 NoneBot 按工作目录转成 _internal.plugins.*。
        for name in modules:
            plugin = nonebot.load_plugin(name)
            if plugin is not None:
                loaded.add(plugin.module_name)
    else:
        plugins = nonebot.load_plugins(directory)
        if modules:
            loaded.update(p.module_name for p in plugins)

    expected = {"nonebot.plugins.echo", *modules}
    missing = expected - loaded
    if missing:
        logger.warning(
            "插件加载不完整，成功 {}/{} 个，未加载 {}",
            len(expected) - len(missing),
            len(expected),
            "、".join(_safe_module(name) for name in sorted(missing)),
        )
    elif not modules:
        logger.warning("未发现业务插件，请检查 plugins 目录")
    else:
        logger.info("插件加载完成，共 {} 个", len(expected))
