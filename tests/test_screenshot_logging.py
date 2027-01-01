"""Verify screenshot diagnostics through both callers without launching Chromium."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin

import utils.screenshot.screenshot as ss

URL = "https://example.invalid/opus/123?token=sample-redirect"


@pytest.fixture
def capture(monkeypatch):
    page = MagicMock(
        url=URL,
        goto=AsyncMock(return_value=SimpleNamespace(status=200)),
        close=AsyncMock(),
        set_viewport_size=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        wait_for_timeout=AsyncMock(),
    )
    shot = ss.DynamicScreenshot()
    shot.browser_context = SimpleNamespace(new_page=AsyncMock(return_value=page))
    for attr, result in (
        ("_wait_for_dynamic_content", True),
        ("_is_opus_page_ready", True),
        ("_is_login_interstitial", False),
        ("_find_dynamic_card", object()),
        ("_capture_dynamic_card", b"image"),
    ):
        monkeypatch.setattr(shot, attr, AsyncMock(return_value=result))
    monkeypatch.setattr(ss, "Stealth", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(ss.DynamicScreenshot, "browser_ready", True)
    monkeypatch.setattr(ss, "dynamic_screenshot", shot)
    monkeypatch.setattr(ss, "_screenshot_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(ss, "_close_lock", asyncio.Lock())
    output = []
    handler = logger.add(output.append, level=0, diagnose=False)
    try:
        yield shot, page, output
    finally:
        logger.remove(handler)
    assert "sample-redirect" not in "".join(output)
    assert not any(
        "https://" in item.record["message"]
        for item in output
        if item.record["function"] == "_navigate_dynamic_page"
    )


def warnings(output):
    return [item.record["message"] for item in output if item.record["level"].no >= 30]


@pytest.mark.parametrize("caller", ["dynamic_monitor", "bilibili_link_parser"])
async def test_caller_does_not_repeat_screenshot_error(capture, caller, monkeypatch):
    shot, page, output = capture
    plugin = _load_plugin(f"screenshot_log_{caller}", caller)
    dynamic = SimpleNamespace(
        id=123, is_article=False, url="https://t.bilibili.com/123"
    )
    if caller == "dynamic_monitor":
        mod = plugin.dynamic_monitor
        monkeypatch.setattr(mod, "get_dynamic_screenshot", ss.get_dynamic_screenshot)
        owner = mod.DynamicMonitor(mod.Config(enable_screenshot=True))
        take = owner._fetch_dynamic_screenshot
    else:
        monkeypatch.setattr(plugin, "get_dynamic_screenshot", ss.get_dynamic_screenshot)

        async def take(dynamic):
            return await plugin._fetch_dynamic_screenshot(dynamic, enabled=True)

    output.clear()
    shot._capture_dynamic_card.side_effect = RuntimeError(URL)
    assert await take(dynamic) is None
    assert dynamic.url == "https://t.bilibili.com/123"
    (warning,) = warnings(output)
    assert all(
        token in warning for token in ("123", "截取卡片", "RuntimeError", "可重试=是")
    )
    page.close.assert_awaited_once()

    shot._capture_dynamic_card.side_effect = None
    page.wait_for_load_state.side_effect = [None, TimeoutError(URL)]
    assert await take(dynamic) == b"image"
    assert dynamic.url == URL
    assert len(warnings(output)) == 1


@pytest.mark.parametrize("action", ["404", "no-response", "timeout", "login"])
async def test_page_failure_is_classified_once(capture, action):
    shot, page, output = capture
    if action == "404":
        page.url = "https://example.invalid/404?token=sample-redirect"
    elif action == "no-response":
        page.goto.return_value = None
    elif action == "timeout":
        page.goto.side_effect = TimeoutError(URL)
    else:
        shot._is_login_interstitial.return_value = True
    data, error, url = await ss.get_dynamic_screenshot(123)
    assert data is url is None
    assert error and "https://" not in error
    assert page.goto.await_count == 2
    page.close.assert_awaited_once()
    (warning,) = warnings(output)
    assert "123" in warning and "加载页面" in warning
    assert ("动态不存在" in warning) == (action == "404")
    assert ("可重试=否" in warning) == (action == "404")


async def test_lazy_browser_failure_only_reports_type(capture, monkeypatch):
    _, _, output = capture
    monkeypatch.setattr(ss.DynamicScreenshot, "browser_ready", False)
    monkeypatch.setattr(ss, "PLAYWRIGHT_AVAILABLE", True)
    monkeypatch.setattr(ss.BilibiliConfig, "get_bilibili_cookie", lambda: "")
    monkeypatch.setattr(ss, "_init_browser", AsyncMock(side_effect=RuntimeError(URL)))
    image, error, url = await ss.get_dynamic_screenshot(123)
    assert image is url is None and error
    (warning,) = warnings(output)
    assert all(token in warning for token in ("123", "初始化浏览器", "RuntimeError"))


async def test_browser_readiness_error_still_allows_fallback(capture, monkeypatch):
    _, _, output = capture

    def broken_browser(_):
        raise RuntimeError(URL)

    monkeypatch.setattr(ss.DynamicScreenshot, "browser_ready", property(broken_browser))
    image, error, url = await ss.get_dynamic_screenshot(123)
    assert image is url is None and error
    (warning,) = warnings(output)
    assert all(token in warning for token in ("123", "检查浏览器", "RuntimeError"))


@pytest.mark.parametrize(
    ("statuses", "login", "reasons", "render_checks"),
    [
        ((200, 200), True, ("命中登录墙",), 2),
        ((200, 200), False, ("动态内容未渲染",), 2),
        ((429, 429), False, ("HTTP 429 限流",), 0),
        ((503, 503), False, ("HTTP 503 服务端错误",), 0),
        ((429, 502), False, ("HTTP 429 限流", "HTTP 502 服务端错误"), 0),
        ((503, 200), True, ("HTTP 503 服务端错误", "命中登录墙"), 1),
        ((404, 429), False, ("HTTP 429 限流",), 0),
    ],
)
async def test_unavailable_candidates_have_one_safe_diagnostic(
    capture, statuses, login, reasons, render_checks
):
    shot, page, output = capture
    page.goto.side_effect = [SimpleNamespace(status=status) for status in statuses]
    shot._wait_for_dynamic_content.return_value = False
    shot._is_login_interstitial.return_value = login
    if not render_checks:
        # 明确的 HTTP 故障优先于错误页面的重定向路径。
        page.url = "https://example.invalid/404?token=sample-redirect"

    image, error, url = await ss.get_dynamic_screenshot(123)
    assert image is url is None
    assert page.goto.await_count == 2
    assert shot._wait_for_dynamic_content.await_count == render_checks
    assert shot._is_login_interstitial.await_count == render_checks
    shot._capture_dynamic_card.assert_not_awaited()
    page.close.assert_awaited_once()
    (warning,) = warnings(output)
    summary = "；".join(reasons)
    assert error == f"截图失败: {summary}"
    assert f"阶段=加载页面，原因={summary}，可重试=是" in warning


@pytest.mark.parametrize("status", [200, 429, 500])
async def test_blocked_first_candidate_falls_back_without_warning(capture, status):
    shot, page, output = capture
    page.goto.side_effect = [
        SimpleNamespace(status=status),
        SimpleNamespace(status=200),
    ]
    if status == 200:
        shot._wait_for_dynamic_content.side_effect = [False, True]
        shot._is_login_interstitial.side_effect = [True, False]
    assert await ss.get_dynamic_screenshot(123) == (b"image", None, URL)
    assert page.goto.await_count == 2
    assert not warnings(output)


async def test_login_detection_exception_does_not_reveal_url(capture):
    shot, page, output = capture
    shot._wait_for_dynamic_content.return_value = False
    shot._is_login_interstitial.side_effect = RuntimeError(URL)
    assert await ss.get_dynamic_screenshot(123) == (
        None,
        "截图失败: RuntimeError",
        None,
    )
    assert page.goto.await_count == 2
    (warning,) = warnings(output)
    assert "RuntimeError" in warning and "可重试=是" in warning
