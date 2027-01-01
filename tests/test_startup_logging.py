"""Exercise NoneBot's real bootstrap logger without loading ORM or starting a bot."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("level", ["TRACE", "DEBUG", "WARNING"])
def test_init_hides_config_and_restores_terminal_level(tmp_path, level):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / ".env").write_text(
        f"LOG_LEVEL={level}\nWEB_SECRET_KEY=dotenv-marker\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import os
import runpy
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import nonebot
from nonebot.log import logger

class StopAfterInit(BaseException):
    pass

with (
    patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
    patch.object(nonebot, "load_plugin", side_effect=StopAfterInit),
):
    try:
        runpy.run_path(os.path.join(sys.argv[1], "bot.py"))
    except StopAfterInit:
        pass
config = nonebot.get_driver().config
assert config.web_secret_key == "dotenv-marker"
assert config.sqlalchemy_database_url == os.environ["SQLALCHEMY_DATABASE_URL"]
# Plugins may parse the same environment after terminal initialization.
from nonebot.config import Config

sink = logger.add("trace.log", level="TRACE", diagnose=False)
try:
    assert Config(_env_file=".env").web_secret_key == "dotenv-marker"
    logger.trace("runtime trace active")
finally:
    logger.remove(sink)
logger.log(config.log_level, "runtime logging active")
""",
            str(root),
        ],
        cwd=tmp_path,
        env={
            "SQLALCHEMY_DATABASE_URL": "postgresql://user:db-marker@example.invalid/db"
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    disk = (tmp_path / "trace.log").read_text(encoding="utf-8")
    assert "runtime trace active" in disk
    assert "dotenv-marker" not in disk
    assert "dotenv-marker" not in output
    assert "db-marker" not in output
    assert ("Current Env" in output) == (level != "WARNING")
    assert "runtime logging active" in output
