"""截图服务须释放 Context、Browser 和 Playwright driver。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

import utils.screenshot.screenshot as ss
from shared.security import browser as browser_policy
from utils.bilibili_api.config import BilibiliConfig


def _runtime():
    context = SimpleNamespace(close=AsyncMock(), add_cookies=AsyncMock())
    browser = SimpleNamespace(close=AsyncMock(), is_connected=Mock(return_value=True))
    context.browser = browser
    playwright = SimpleNamespace(
        stop=AsyncMock(),
        chromium=SimpleNamespace(
            launch_persistent_context=AsyncMock(return_value=context)
        ),
    )
    manager = SimpleNamespace(
        start=AsyncMock(return_value=playwright), __aexit__=playwright.stop
    )
    return SimpleNamespace(
        context=context, browser=browser, playwright=playwright, manager=manager
    )


@pytest.fixture
def runtime(monkeypatch):
    runtime = _runtime()
    runtime.factory = MagicMock(return_value=runtime.manager)
    monkeypatch.setattr(ss, "async_playwright", runtime.factory)
    monkeypatch.setattr(ss, "PLAYWRIGHT_AVAILABLE", True)
    monkeypatch.setattr(BilibiliConfig, "get_bilibili_cookie", lambda: "audit=value")
    monkeypatch.setattr(browser_policy, "_seed_profile", Mock(return_value=()))
    runtime.verify = AsyncMock()
    monkeypatch.setattr(browser_policy, "_verify_profile", runtime.verify)
    return runtime


def _assert_closed(runtime, context=1, browser=1, playwright=1):
    assert runtime.context.close.await_count == context
    assert runtime.browser.close.await_count == browser
    assert runtime.playwright.stop.await_count == playwright


async def test_close_releases_all_resources_once_in_reverse_order(runtime):
    calls = Mock()
    calls.attach_mock(runtime.context.close, "context")
    calls.attach_mock(runtime.browser.close, "browser")
    calls.attach_mock(runtime.playwright.stop, "playwright")
    shot = ss.DynamicScreenshot()

    assert await shot.init_browser()
    assert shot.browser_context is runtime.context
    await shot.close_browser()
    await shot.close_browser()

    assert shot.browser_context is None
    _assert_closed(runtime)
    assert [call[0] for call in calls.mock_calls] == [
        "context",
        "browser",
        "playwright",
    ]


async def test_reinitialize_releases_old_resources_before_replacing_them(runtime):
    replacement = _runtime()
    runtime.factory.side_effect = [runtime.manager, replacement.manager]
    shot = ss.DynamicScreenshot()

    assert await shot.init_browser()
    assert await shot.init_browser()

    _assert_closed(runtime)
    _assert_closed(replacement, context=0, browser=0, playwright=0)
    assert shot.browser_context is replacement.context
    await shot.close_browser()
    _assert_closed(replacement)


@pytest.mark.parametrize(
    ("stage", "closed"),
    [
        ("start", (0, 0, 1)),
        ("launch", (0, 0, 1)),
        ("verify", (1, 1, 1)),
        ("add_cookies", (1, 1, 1)),
    ],
)
@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_initialization_releases_acquired_resources(
    runtime, stage, closed, cancel
):
    operation = {
        "start": runtime.manager.start,
        "launch": runtime.playwright.chromium.launch_persistent_context,
        "verify": runtime.verify,
        "add_cookies": runtime.context.add_cookies,
    }[stage]
    shot = ss.DynamicScreenshot()
    if cancel:
        started = asyncio.Event()

        async def wait_for_cancel(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        operation.side_effect = wait_for_cancel
        task = asyncio.create_task(shot.init_browser())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        operation.side_effect = RuntimeError("initialization failed")
        assert not await shot.init_browser()

    assert shot.browser_context is None
    _assert_closed(runtime, *closed)
    if stage in ("start", "launch", "verify"):
        runtime.context.add_cookies.assert_not_awaited()
    await shot.close_browser()
    _assert_closed(runtime, *closed)


@pytest.mark.parametrize("resource", ["context", "browser", "playwright"])
async def test_cleanup_failure_does_not_skip_remaining_resources(runtime, resource):
    operation = {
        "context": runtime.context.close,
        "browser": runtime.browser.close,
        "playwright": runtime.playwright.stop,
    }[resource]
    operation.side_effect = RuntimeError("cleanup failed")
    shot = ss.DynamicScreenshot()
    assert await shot.init_browser()

    await shot.close_browser()

    assert shot.browser_context is None
    _assert_closed(runtime)


async def test_close_during_initialization_waits_and_releases_resources(runtime):
    started = asyncio.Event()
    resume = asyncio.Event()

    async def start():
        started.set()
        await resume.wait()
        return runtime.playwright

    runtime.manager.start.side_effect = start
    shot = ss.DynamicScreenshot()
    init = asyncio.create_task(shot.init_browser())
    await started.wait()
    close = asyncio.create_task(shot.close_browser())
    await asyncio.sleep(0)
    assert not close.done()
    resume.set()
    assert await init
    await close

    assert shot.browser_context is None
    _assert_closed(runtime)


async def test_crashed_browser_is_rebuilt_on_next_screenshot(runtime, monkeypatch):
    replacement = _runtime()
    runtime.factory.side_effect = [runtime.manager, replacement.manager]
    runtime.browser.is_connected = Mock(return_value=True)
    replacement.browser.is_connected = Mock(return_value=True)
    shot = ss.DynamicScreenshot()
    monkeypatch.setattr(ss, "dynamic_screenshot", shot)
    capture = AsyncMock(return_value=(b"img", None, None))
    monkeypatch.setattr(shot, "get_dynamic_screenshot", capture)

    assert await shot.init_browser()
    assert shot.browser_alive
    runtime.browser.is_connected.return_value = False  # Chromium 被 OOM 杀掉
    runtime.context.close.side_effect = RuntimeError("Target closed")
    assert not shot.browser_alive

    assert await ss.get_dynamic_screenshot(1) == (b"img", None, None)

    assert shot.browser_context is replacement.context
    assert shot.browser_alive
    capture.assert_awaited_once()
    await shot.close_browser()


async def test_close_waits_for_inflight_screenshot_and_blocks_new_ones(
    runtime, monkeypatch
):
    """动态监控停止/改 Cookie 时关闭共享浏览器，不能打断链接解析正在进行的截图。"""
    shot = ss.DynamicScreenshot()
    monkeypatch.setattr(ss, "dynamic_screenshot", shot)
    monkeypatch.setattr(ss, "_screenshot_semaphore", asyncio.Semaphore(2))
    runtime.browser.is_connected = Mock(return_value=True)
    assert await shot.init_browser()

    started, release = asyncio.Event(), asyncio.Event()

    async def capture(*_args, **_kwargs):
        started.set()
        await release.wait()
        return b"img", None, None

    monkeypatch.setattr(shot, "get_dynamic_screenshot", capture)
    inflight = asyncio.create_task(ss.get_dynamic_screenshot(1))
    await started.wait()

    closing = asyncio.create_task(ss.close_screenshot_service())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not closing.done()
    assert shot.browser_context is not None  # 截图还在跑，浏览器不能被关

    release.set()
    assert await inflight == (b"img", None, None)
    await closing
    assert shot.browser_context is None
    # 名额已归还，后续截图不会被卡住
    assert ss._screenshot_semaphore._value == 2


async def test_init_service_waits_for_inflight_screenshot(runtime, monkeypatch):
    """监控启动/热重载重新初始化浏览器时，不能杀掉链接解析正在进行的截图。"""
    shot = ss.DynamicScreenshot()
    monkeypatch.setattr(ss, "dynamic_screenshot", shot)
    monkeypatch.setattr(ss, "_screenshot_semaphore", asyncio.Semaphore(2))
    runtime.browser.is_connected = Mock(return_value=True)
    assert await shot.init_browser()
    old_context = shot.browser_context

    started, release = asyncio.Event(), asyncio.Event()

    async def capture(*_args, **_kwargs):
        started.set()
        await release.wait()
        return b"img", None, None

    monkeypatch.setattr(shot, "get_dynamic_screenshot", capture)
    inflight = asyncio.create_task(ss.get_dynamic_screenshot(1))
    await started.wait()

    reinit = asyncio.create_task(ss.init_screenshot_service())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not reinit.done()
    assert shot.browser_context is old_context  # 截图还在跑，旧浏览器不能被替换
    runtime.context.close.assert_not_awaited()

    release.set()
    assert await inflight == (b"img", None, None)
    await reinit
    assert ss._screenshot_semaphore._value == 2
    await shot.close_browser()


async def test_cookie_switch_waits_for_active_capture_and_rebuilds_once(
    runtime, monkeypatch
):
    replacement = _runtime()
    runtime.factory.side_effect = [runtime.manager, replacement.manager]
    runtime.browser.is_connected = replacement.browser.is_connected = lambda: True
    shot = ss.DynamicScreenshot()
    monkeypatch.setattr(ss, "dynamic_screenshot", shot)
    monkeypatch.setattr(ss, "_screenshot_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(ss, "_close_lock", asyncio.Lock())
    started, release = asyncio.Event(), asyncio.Event()
    contexts = {}

    async def capture(dynamic_id, **kwargs):
        contexts[dynamic_id] = shot.browser_context
        if dynamic_id == 1:
            started.set()
            await release.wait()
        return b"img", None, None

    monkeypatch.setattr(shot, "get_dynamic_screenshot", capture)
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(ss.get_dynamic_screenshot(1))
            await started.wait()
            monkeypatch.setattr(
                BilibiliConfig, "get_bilibili_cookie", lambda: "audit=new"
            )
            for i in (2, 3):
                tasks.create_task(ss.get_dynamic_screenshot(i))
            await asyncio.sleep(0)
            runtime.context.close.assert_not_awaited()
            assert set(contexts) == {1}
            release.set()

    assert contexts[1] is runtime.context
    assert contexts[2] is contexts[3] is replacement.context
    assert replacement.context.add_cookies.await_args.args[0][0]["value"] == "new"
    _assert_closed(runtime)
    await shot.close_browser()
    _assert_closed(replacement)
