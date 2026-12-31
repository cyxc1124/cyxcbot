"""Disabling Web Admin should also skip the background log sink."""

import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.parametrize("value", ["0", "false", "NO", " False "])
def test_disabled_web_settings(value, monkeypatch):
    from admin.config import is_web_admin_enabled

    monkeypatch.setenv("WEB_ADMIN_ENABLED", value)
    assert not is_web_admin_enabled()
    monkeypatch.delenv("WEB_ADMIN_ENABLED")
    assert is_web_admin_enabled()


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_bootstrap_only_installs_web_sink_when_enabled(tmp_path, enabled):
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "WEB_ADMIN_ENABLED": enabled,
        },
        check=True,
        timeout=30,
    )


if __name__ == "__main__":
    import nonebot
    from nonebot.log import logger

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from admin.config import is_web_admin_enabled
    from shared.logging import broadcast

    with (
        patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
        patch.object(nonebot, "load_plugins"),
    ):
        runpy.run_path(str(root / "bot.py"))
    logger.info("independent-channel-probe")
    logger.complete()
    assert broadcast._installed == is_web_admin_enabled()
    assert (broadcast._hub is not None) == is_web_admin_enabled()
    path = next(Path("data/logs").glob("*.log"))
    assert "independent-channel-probe" in path.read_text(encoding="utf-8")
