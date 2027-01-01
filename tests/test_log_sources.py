"""Check real third-party logger setup, using only in-memory databases."""

import asyncio
import json
import logging
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PROTECTED_SOURCES = (
    "aiohttp.client",
    "playwright",
    "aiosqlite",
    "sqlalchemy.engine.Engine",
    "alembic",
    "httpcore",
    "httpx",
)


@pytest.mark.parametrize(
    ("initial", "override"),
    [("CRITICAL", None), ("TRACE", "env"), ("DEBUG", "file")],
)
def test_source_policy_survives_plugin_load_and_output_changes(
    tmp_path, initial, override
):
    # NoneBot and uvicorn.Config replace global logging state.
    env = {
        "HOME": str(tmp_path),
        "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        "SQLALCHEMY_ECHO": "true",
        "SQLALCHEMY_ENGINE_OPTIONS": json.dumps(
            {
                "echo": True,
                "echo_pool": "debug",
                "hide_parameters": False,
                "execution_options": {"probe": "default"},
            }
        ),
        "SQLALCHEMY_BINDS": json.dumps(
            {
                "secondary": {
                    "url": "sqlite+aiosqlite:///:memory:",
                    "echo": "debug",
                    "echo_pool": True,
                    "hide_parameters": False,
                    "execution_options": {"probe": "secondary"},
                }
            }
        ),
        "LOG_LEVEL": initial,
        "WEB_ADMIN_ENABLED": "true",
    }
    if override == "file":
        (tmp_path / ".env.prod").write_text("APSCHEDULER_LOG_LEVEL=40\n")
    elif override:
        env["APSCHEDULER_LOG_LEVEL"] = "40"
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), override or ""],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "first-service" not in output
    assert "second-service" in output
    assert "first-job" not in output and "first-added" not in output
    assert ("second-job" in output) == (override is None)
    assert "private-marker" not in output + result.stderr


async def _check_engines():
    import nonebot_plugin_orm as orm
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    orm._init_engines()
    try:
        assert set(orm._engines) == {"", "secondary"}
        for key, engine in orm._engines.items():
            assert not engine.echo and not engine.pool.echo
            assert engine.get_execution_options()["probe"] == (key or "default")
            params = {"value": "private-marker"}
            async with engine.connect() as conn:
                query = text('SELECT :value AS "private-marker-column"')
                assert (await conn.scalar(query, params)) == "private-marker"
                with pytest.raises(DBAPIError) as exc:
                    await conn.execute(text("SELECT :value FROM missing_table"), params)
                assert "private-marker" not in str(exc.value)
    finally:
        for engine in orm._engines.values():
            await engine.dispose()


async def _emit_client_errors():
    from aiohttp import MultipartWriter
    from aiohttp.payload import BytesPayload

    class FailingPart(BytesPayload):
        @property
        def autoclose(self):
            return False

        async def close(self):
            raise ValueError("private-marker")

    writer = MultipartWriter()
    writer.append_payload(FailingPart(b"sample"))
    # aiohttp supplies the exception as both a format argument and exc_info.
    await writer.close()
    logging.getLogger("aiohttp.client").warning(
        "Could not read .netrc file: %s", OSError("private-marker")
    )
    try:
        raise ValueError("private-marker")
    except ValueError as exc:
        logging.getLogger("playwright").exception("Error occurred in event listener")
        logging.getLogger("playwright").exception(f"preformatted: {exc}")
        logging.getLogger("aiohttp.websocket").warning(
            "handshake %s: %s", "private-marker", exc, exc_info=True
        )


async def _check():
    import nonebot
    import uvicorn
    from nonebot.log import logger

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from shared.config.types import AppConfigSnapshot
    from shared.logging.broadcast import bridge_uvicorn_loggers, get_log_hub
    from shared.logging.levels import on_config_reload

    with (
        patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
        patch.object(
            nonebot,
            "load_plugins",
            side_effect=lambda _: nonebot.load_plugin("nonebot_plugin_apscheduler"),
        ),
        patch.object(uvicorn, "run", side_effect=uvicorn.Config),
    ):
        runpy.run_path(str(root / "bot.py"), run_name="__main__")

    job = logging.getLogger("apscheduler.executors.default")
    override = bool(sys.argv[1])
    assert job.getEffectiveLevel() == (logging.ERROR if override else logging.DEBUG)
    service = logging.getLogger("uvicorn.error")
    assert service.getEffectiveLevel() == logging.DEBUG

    for stage, terminal, file in (
        ("first", "INFO", "DEBUG"),
        ("second", "TRACE", "CRITICAL"),
    ):
        if stage == "second":
            bridge_uvicorn_loggers()
        await on_config_reload(
            AppConfigSnapshot(log_level=terminal, log_file_level=file)
        )
        service.debug("%s-service", stage)
        service.debug("< Authorization: private-marker")
        logging.getLogger("uvicorn.asgi").log(5, "private-marker")
        logging.getLogger("uvicorn.access").info("private-marker")
        job.info("Running job %s-job", stage)
        logging.getLogger("apscheduler.scheduler").info("Added job %s-added", stage)
        job.warning("%s-schedule-warning", stage)
        for name in PROTECTED_SOURCES:
            source = logging.getLogger(name)
            source.info("private-marker")
            source.warning("%s-%s-warning", stage, name)
        logging.getLogger("aiohttp.client").warning(
            "%s proxies %s are not supported, ignoring",
            "HTTPS",
            "https://example.invalid/?private-marker",
        )
        logging.getLogger("aiohttp.internal").warning(
            "Can not load cookies: Illegal cookie name %r", "private-marker"
        )
        logging.getLogger("aiohttp.websocket").warning(
            "%s: Client protocols %r don’t overlap server-known ones %r",
            "client",
            ["private-marker"],
            [],
        )
        await _emit_client_errors()
    await _check_engines()
    await logger.complete()
    web = get_log_hub().recent(limit=0)
    disk = next(Path("data/logs").glob("*.log")).read_text(encoding="utf-8")
    for output in (disk, "\n".join(entry.message for entry in web)):
        assert "private-marker" not in output
        assert output.count("first-service") == 1
        assert output.count("first-job") == (0 if override else 1)
        assert output.count("first-added") == (0 if override else 1)
        assert ("first-schedule-warning" in output) == (not override)
        assert "Error occurred in event listener (ValueError)" in output
        assert "Failed to close multipart part 0 (ValueError)" in output
        assert "aiohttp.client test_log_sources.py:" in output
        assert "aiohttp.websocket test_log_sources.py:" in output
        assert "playwright test_log_sources.py:" in output
        for name in PROTECTED_SOURCES:
            assert output.count(f"first-{name}-warning") == 1
    assert [
        entry.level
        for entry in web
        if "Failed to close multipart part" in entry.message
    ] == ["ERROR", "ERROR"]
    assert [
        entry.level
        for entry in web
        if "aiohttp.client test_log_sources.py:" in entry.message
    ] == ["WARNING", "WARNING"]
    assert all(entry.level == "DEBUG" for entry in web if "-job" in entry.message)
    assert "second-service" not in disk
    assert "second-playwright-warning" not in disk
    assert any(entry.message == "second-service" for entry in web)
    assert any(entry.message == "second-playwright-warning" for entry in web)


if __name__ == "__main__":
    asyncio.run(_check())
