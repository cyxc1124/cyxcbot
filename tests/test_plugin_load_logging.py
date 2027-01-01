"""Boot NoneBot in isolation without starting a listener or touching a real database."""

import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


def _boot(tmp_path, layout):
    # NoneBot 的管理器和导入钩子是进程全局状态。
    return subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), layout],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "WEB_ADMIN_ENABLED": "true",
            "LOG_LEVEL": "TRACE",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("layout", ["source", "frozen"])
def test_partial_plugin_failure_keeps_successful_plugins_and_safe_logs(
    tmp_path, layout
):
    root = tmp_path / "_internal" if layout == "frozen" else tmp_path
    plugins = root / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "__init__.py").write_text("", encoding="utf-8")
    (plugins / "_hidden.py").write_text(
        "raise RuntimeError('private-hidden')", encoding="utf-8"
    )
    (plugins / "working.py").write_text("ready = True", encoding="utf-8")
    (plugins / "broken.py").write_text(
        "try:\n    raise ValueError('private-cause')\n"
        "except ValueError:\n    raise RuntimeError('private-detail')\n",
        encoding="utf-8",
    )
    result = _boot(tmp_path, layout)
    assert result.returncode == 0, result.stderr
    assert "private-" not in result.stdout + result.stderr
    disk = next((tmp_path / "data/logs").glob("*.log")).read_text(encoding="utf-8")
    web = (tmp_path / "web.txt").read_text(encoding="utf-8")
    for channel in (result.stdout, disk, web):
        assert "插件加载完成" not in channel
        assert "private-" not in channel and "_hidden" not in channel
        assert channel.count("插件导入失败") == 1
        assert "RuntimeError" in channel and "broken.py:4" in channel
        assert "插件加载不完整" in channel and "未加载 plugins.broken" in channel
        assert "成功 2/3" in channel


def test_discovery_failure_still_aborts_without_printing_exception(tmp_path):
    result = _boot(tmp_path, "fatal")
    assert result.returncode == 1
    assert "插件加载中断（RuntimeError" in result.stdout
    assert "插件加载完成" not in result.stdout
    assert "private-" not in result.stdout + result.stderr


def test_orm_import_failure_is_not_retried_or_exposed(tmp_path):
    package = tmp_path / "nonebot_plugin_orm"
    package.mkdir()
    (package / "__init__.py").write_text(
        "with open('attempts', 'a') as f: f.write('1')\n"
        "raise RuntimeError('private-orm-import')\n",
        encoding="utf-8",
    )
    result = _boot(tmp_path, "orm-import")
    assert result.returncode == 1
    assert (tmp_path / "attempts").read_text() == "1"
    assert result.stdout.count("插件导入失败 nonebot_plugin_orm") == 1
    assert "RuntimeError" in result.stdout
    assert "private-" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr


def test_orm_discovery_error_aborts_safely(tmp_path):
    result = _boot(tmp_path, "orm-discovery")
    assert result.returncode == 1
    assert "数据库插件加载中断（RuntimeError" in result.stdout
    assert "private-" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("echo", [True, False])
def test_summary_tracks_builtin_and_skips_hidden_names(monkeypatch, echo):
    from types import SimpleNamespace

    from nonebot.log import logger

    from shared.logging import plugin_loading

    def module(name):
        return SimpleNamespace(module_name=name)

    monkeypatch.setattr(
        plugin_loading.pkgutil,
        "iter_modules",
        lambda _: [SimpleNamespace(name="ok"), SimpleNamespace(name="_hidden")],
    )
    monkeypatch.setattr(
        plugin_loading.nonebot,
        "load_builtin_plugins",
        lambda _: [module("nonebot.plugins.echo")] if echo else [],
    )
    monkeypatch.setattr(
        plugin_loading.nonebot,
        "load_plugins",
        lambda _: [module("plugins.ok")],
    )
    messages = []
    sink = logger.add(lambda message: messages.append(message.record["message"]))
    try:
        plugin_loading.load_runtime_plugins(None)
    finally:
        logger.remove(sink)
    if echo:
        assert messages == ["插件加载完成，共 2 个"]
    else:
        assert messages == ["插件加载不完整，成功 1/2 个，未加载 nonebot.plugins.echo"]


if __name__ == "__main__":
    import nonebot
    from nonebot.log import logger

    repo = Path(__file__).resolve().parents[1]
    package_root = Path.cwd()
    if sys.argv[1] == "frozen":
        package_root /= "_internal"
        sys.frozen = True
        sys._MEIPASS = str(package_root)
    sys.path[:0] = [str(package_root), str(repo)]
    from shared.logging.broadcast import get_log_hub

    if sys.argv[1] in ("fatal", "orm-discovery"):

        def fail(_):
            raise RuntimeError("private-discovery")

        if sys.argv[1] == "orm-discovery":
            nonebot.load_plugin = fail
        else:
            nonebot.load_plugins = fail

    with patch("shared.db.alembic_repair.repair_alembic_version_if_needed"):
        runpy.run_path(str(repo / "bot.py"))
    logger.complete()
    assert nonebot.get_plugin("working").module.ready
    assert nonebot.get_plugin("broken") is None
    Path("web.txt").write_text(
        "\n".join(e.message for e in get_log_hub().recent(limit=0)),
        encoding="utf-8",
    )
