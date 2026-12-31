"""Verify the SQLite source threshold before any output filter runs."""

import asyncio
import logging
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


def test_sqlite_parameters_stay_out_of_logs(tmp_path):
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "LOG_LEVEL": "INFO",
            "LOG_FILE_LEVEL": "DEBUG",
            "WEB_ADMIN_ENABLED": "true",
        },
        check=True,
        capture_output=True,
        timeout=30,
    )


async def _check():
    import aiosqlite
    import nonebot
    from nonebot.log import logger

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from shared.logging.broadcast import get_log_hub

    with (
        patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
        patch.object(nonebot, "load_plugins"),
    ):
        runpy.run_path(str(root / "bot.py"))

    async with aiosqlite.connect(":memory:") as db:
        await db.execute_fetchall("SELECT ?", ("bound-value-marker",))
    logging.getLogger("aiosqlite").warning("driver-warning")
    logging.getLogger("test.client").debug("business-debug")
    await logger.complete()
    history = "\n".join(row.message for row in get_log_hub().recent(limit=0))
    disk = next(Path("data/logs").glob("*.log")).read_text(encoding="utf-8")
    for output in (history, disk):
        assert "bound-value-marker" not in output
        assert "driver-warning" in output
        assert "business-debug" in output


if __name__ == "__main__":
    asyncio.run(_check())
