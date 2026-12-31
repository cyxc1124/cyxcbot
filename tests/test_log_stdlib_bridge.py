"""Exercise the actual plugin loggers without starting a server or scheduler."""

import logging
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


def test_stdlib_records_reach_loguru_once(tmp_path):
    # NoneBot 初始化和 Uvicorn 的 dictConfig 都会改进程级状态。
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "WEB_ADMIN_ENABLED": "false",
            "LOG_FILE_ENABLED": "false",
        },
        check=True,
        timeout=30,
    )


def _check_bridge():
    import nonebot
    import uvicorn
    from nonebot.log import logger

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from shared.logging.broadcast import bridge_uvicorn_loggers

    # Only prepare the same stdlib loggers as the FastAPI driver.
    with (
        patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
        patch.object(nonebot, "load_plugins"),
        patch.object(uvicorn, "run", side_effect=uvicorn.Config) as start,
    ):
        runpy.run_path(str(root / "bot.py"), run_name="__main__")
        assert start.call_args.kwargs["access_log"] is False

    messages = []
    logger.add(lambda msg: messages.append(msg.record["message"]))
    scheduler = logging.getLogger("apscheduler.executors.default")
    scheduler.warning("before plugin")
    assert messages == ["before plugin"]
    assert nonebot.load_plugin("nonebot_plugin_apscheduler")
    messages.clear()

    scheduler.warning("job")
    logging.getLogger("sqlalchemy.engine.Engine").warning("engine")
    logging.getLogger("alembic.runtime.migration").warning("migration")
    service = logging.getLogger("uvicorn.error")
    access = logging.getLogger("uvicorn.access")
    service.info("before web")
    access.info("ignored")
    bridge_uvicorn_loggers()
    service.info("after web")
    access.info("ignored")
    assert messages == ["job", "engine", "migration", "before web", "after web"]


if __name__ == "__main__":
    _check_bridge()
