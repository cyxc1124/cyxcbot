"""Playwright error details must stay out of QR responses and all log sinks."""

import re
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules
from test_douyin_qrcode_login import (
    isolated_qr_sessions as isolated_qr_sessions,
)
from test_douyin_qrcode_login import (
    qr_runtime as qr_runtime,
)

from shared.douyin import qrcode_login as qr

MARKER = "https://example.invalid/login?session=private-marker"


@pytest.fixture
def logs():
    records = []
    sink = logger.add(records.append, level="DEBUG", diagnose=True)
    try:
        yield records
    finally:
        logger.remove(sink)


async def test_qr_start_correlates_admin_error_with_safe_log(
    qr_runtime, logs, monkeypatch
):
    _ensure_real_db_modules()
    from admin.api.v1.douyin import start_douyin_qrcode_login
    from admin.services import douyin_login

    monkeypatch.setattr(douyin_login, "_current", None)
    qr_runtime.page.goto.side_effect = TimeoutError(MARKER)
    qr_runtime.context.close.side_effect = RuntimeError(MARKER)
    with pytest.raises(HTTPException) as failure:
        await start_douyin_qrcode_login(None)
    assert failure.value.status_code == 502
    detail = failure.value.detail
    assert MARKER not in detail
    reference = re.search(r"错误编号 ([0-9a-f]{12})", detail)[1]
    assert any(
        reference in row and "加载登录页" in row and "TimeoutError" in row
        for row in logs
    )
    assert all(MARKER not in row and row.record["exception"] is None for row in logs)


async def test_qr_installation_guidance_excludes_original_error(qr_runtime, logs):
    launch = qr_runtime.playwright.chromium.launch_persistent_context
    launch.side_effect = RuntimeError("Executable doesn't exist " + MARKER)
    with pytest.raises(qr.DouyinQrcodeError, match="playwright_install.py") as failure:
        await qr.start_qrcode_login()
    assert MARKER not in str(failure.value)
    assert failure.value.__suppress_context__
    assert all(MARKER not in row for row in logs)


@pytest.mark.parametrize("operation", ["refresh", "poll"])
async def test_browser_failures_during_existing_session_are_safe(
    qr_runtime, logs, monkeypatch, operation
):
    sid = (await qr.start_qrcode_login())["session_id"]
    if operation == "refresh":
        monkeypatch.setattr(
            qr, "_trigger_qr_refresh", AsyncMock(side_effect=RuntimeError(MARKER))
        )
        invoke = qr.refresh_qrcode_login
    else:
        qr_runtime.page.url = qr.DOUYIN_HOME
        qr_runtime.context.cookies = AsyncMock(side_effect=RuntimeError(MARKER))
        invoke = qr.poll_qrcode_login
    try:
        with pytest.raises(qr.DouyinQrcodeError, match="错误编号") as failure:
            await invoke(sid)
        assert MARKER not in str(failure.value)
        assert all(MARKER not in row for row in logs)
    finally:
        await qr.close_qr_session(sid)
