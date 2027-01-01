"""Startup uses saved thresholds even before the first driver startup callback."""

import asyncio
import runpy
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from shared.db import alembic_repair  # noqa: E402
from shared.logging.levels import read_startup_levels  # noqa: E402


@pytest.mark.parametrize(
    ("env_levels", "saved", "expected"),
    [
        (
            ("DEBUG", "DEBUG"),
            {"log_level": "ERROR", "log_file_level": "WARNING"},
            ("ERROR", "WARNING"),
        ),
        (
            ("ERROR", "ERROR"),
            {"log_level": "INFO", "log_file_level": "DEBUG"},
            ("INFO", "DEBUG"),
        ),
        (("WARNING", "DEBUG"), {"log_level": "TRACE"}, ("TRACE", "DEBUG")),
        (
            ("WARNING", "INFO"),
            {"log_file_level": "ERROR", "log_level": "unknown"},
            ("WARNING", "ERROR"),
        ),
        (("ERROR", "INFO"), {}, ("ERROR", "INFO")),
    ],
)
def test_levels_during_plugin_loading(tmp_path, env_levels, saved, expected):
    db_path = tmp_path / "startup.db"
    if saved:
        with sqlite3.connect(db_path) as db:
            db.execute(
                "CREATE TABLE shared_db_systemsetting (key TEXT PRIMARY KEY, value TEXT)"
            )
            db.executemany(
                "INSERT INTO shared_db_systemsetting VALUES (?,?)", saved.items()
            )
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "LOG_LEVEL": env_levels[0],
            "LOG_FILE_LEVEL": env_levels[1],
            "WEB_ADMIN_ENABLED": "false",
            "BUILD_NUMBER": "build-test",
            "SQLALCHEMY_DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    disk = next(tmp_path.glob("data/logs/*.log")).read_text(encoding="utf-8")
    for output, level in zip((result.stdout, disk), expected, strict=True):
        assert ("startup-probe-info" in output) == (level in ("INFO", "DEBUG", "TRACE"))
        assert ("BUILD_NUMBER=build-test" in output) == (
            level in ("INFO", "DEBUG", "TRACE")
        )
        assert ("startup-probe-debug" in output) == (level in ("DEBUG", "TRACE"))
        assert "startup-probe-error" in output
        assert "Loaded Config" not in output
    assert ("NoneBot is initializing" in result.stdout) == (
        expected[0] not in ("WARNING", "ERROR")
    )
    if not saved:
        assert not db_path.exists()


def test_missing_columns_do_not_abort_startup_transaction(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("LOG_FILE_LEVEL", "TRACE")
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE shared_db_systemsetting (key TEXT)"))
            assert read_startup_levels(conn) == ("WARNING", "TRACE")
            assert conn.scalar(text("SELECT 1")) == 1
    finally:
        engine.dispose()


def test_async_startup_connection_reads_saved_level(tmp_path, monkeypatch):
    path = tmp_path / "async.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE shared_db_systemsetting (key TEXT, value TEXT)")
        db.execute(
            "INSERT INTO shared_db_systemsetting VALUES ('log_file_level', 'ERROR')"
        )
    seen = []
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    asyncio.run(
        alembic_repair._repair_async(
            f"sqlite+aiosqlite:///{path}",
            lambda conn: seen.append(read_startup_levels(conn)),
        )
    )
    assert seen == [("INFO", "ERROR")]


def test_connection_error_does_not_log_raw_exception(monkeypatch):
    from nonebot.log import logger

    messages = []
    sink = logger.add(messages.append, level=0)
    try:
        with patch.object(
            alembic_repair,
            "_repair_sync",
            side_effect=SQLAlchemyError("private-marker"),
        ):
            alembic_repair.repair_alembic_version_if_needed("postgresql://localhost/db")
    finally:
        logger.remove(sink)
    assert "SQLAlchemyError" in "".join(messages)
    assert "private-marker" not in "".join(messages)


def test_container_entrypoint_passes_startup_output_to_bot():
    script = (ROOT / "docker-entrypoint.sh").read_text()
    assert not any(
        line.strip().startswith(("echo ", "printf ")) for line in script.splitlines()
    )
    assert script.strip().endswith("exec python bot.py")


if __name__ == "__main__":
    import nonebot
    from nonebot.log import logger

    def load_plugins(_directory):
        logger.debug("startup-probe-debug")
        logger.info("startup-probe-info")
        logger.error("startup-probe-error")

    with patch.object(nonebot, "load_plugins", side_effect=load_plugins):
        runpy.run_path(str(ROOT / "bot.py"))
    logger.complete()
