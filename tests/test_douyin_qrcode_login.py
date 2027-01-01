"""Unit tests for Douyin QR login helpers (no Playwright / network)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import shared.douyin.qrcode_login as qr_mod
from shared.douyin.qrcode_login import (
    QR_SELECTORS,
    DouyinQrcodeError,
    DouyinQrSession,
    close_qr_session,
    cookies_to_header,
    has_valid_login_cookie,
    is_logged_in_url,
    poll_qrcode_login,
    refresh_qrcode_login,
)
from shared.security import browser as browser_policy


def test_qr_selectors_prefer_live_hashed_container():
    # Live panel: .XI37I0dP > img.RhjdbXj8[aria-label=二维码]
    assert QR_SELECTORS[0] == ".XI37I0dP img"
    assert "img.RhjdbXj8" in QR_SELECTORS
    assert ".XI37I0dP" in QR_SELECTORS
    assert any("二维码" in s for s in QR_SELECTORS)


@pytest.mark.asyncio
async def test_refresh_requires_existing_session():
    with pytest.raises(DouyinQrcodeError, match="缺少|不存在|过期"):
        await refresh_qrcode_login("")
    with pytest.raises(DouyinQrcodeError, match="不存在|过期"):
        await refresh_qrcode_login("no-such-session")


def test_cookies_to_header_and_sessionid_check():
    cookies = [
        {"name": "ttwid", "value": "a"},
        {"name": "sessionid", "value": "sid123"},
        {"name": "empty", "value": None},
    ]
    header = cookies_to_header(cookies)
    assert "ttwid=a" in header
    assert "sessionid=sid123" in header
    assert "empty=" not in header
    assert has_valid_login_cookie(cookies)
    assert not has_valid_login_cookie([{"name": "ttwid", "value": "a"}])


def test_is_logged_in_url():
    assert is_logged_in_url("https://www.douyin.com/")
    assert is_logged_in_url("https://www.douyin.com/user/self")
    assert is_logged_in_url("https://www.douyin.com/user/xxx")
    assert not is_logged_in_url("https://www.douyin.com/passport/login")
    assert not is_logged_in_url("https://example.com/")


def _make_fake_session(session_id: str = "abc123def456") -> DouyinQrSession:
    browser = MagicMock()
    browser.close = AsyncMock()
    playwright = MagicMock()
    playwright.stop = AsyncMock()
    page = MagicMock()
    page.url = "https://www.douyin.com/user/self"
    page.inner_text = AsyncMock(return_value="")
    context = MagicMock()
    context.cookies = AsyncMock(return_value=[])
    return DouyinQrSession(
        session_id=session_id,
        image_base64="old",
        playwright=playwright,
        browser=browser,
        context=context,
        page=page,
    )


@pytest.fixture
def qr_runtime(monkeypatch, isolated_qr_sessions):
    browser = SimpleNamespace(close=AsyncMock())
    page = SimpleNamespace(goto=AsyncMock(), wait_for_timeout=AsyncMock())
    context = SimpleNamespace(
        browser=browser,
        close=AsyncMock(),
        new_page=AsyncMock(return_value=page),
        add_init_script=AsyncMock(),
    )
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(
            launch_persistent_context=AsyncMock(return_value=context)
        ),
        stop=AsyncMock(),
    )
    manager = SimpleNamespace(
        start=AsyncMock(return_value=playwright), __aexit__=playwright.stop
    )
    monkeypatch.setattr(qr_mod, "async_playwright", lambda: manager)
    monkeypatch.setattr(browser_policy, "_seed_profile", lambda profile: ())
    verify = AsyncMock()
    monkeypatch.setattr(browser_policy, "_verify_profile", verify)
    monkeypatch.setattr(
        qr_mod,
        "_wait_for_qr_element",
        AsyncMock(
            return_value=SimpleNamespace(screenshot=AsyncMock(return_value=b"png"))
        ),
    )
    return SimpleNamespace(
        browser=browser,
        context=context,
        page=page,
        playwright=playwright,
        verify=verify,
    )


async def test_unclaimed_qr_expires_without_another_request(qr_runtime, monkeypatch):
    monkeypatch.setattr(qr_mod, "_SESSION_TTL_SECONDS", 0.03)
    sid = (await qr_mod.start_qrcode_login())["session_id"]
    session = qr_mod._sessions[sid]
    await asyncio.wait_for(session.expiry_task, 2)
    assert sid not in qr_mod._sessions
    assert session.closed
    qr_runtime.context.close.assert_awaited_once()
    qr_runtime.playwright.stop.assert_awaited_once()


@pytest.mark.parametrize("operation", ["refresh", "poll"])
async def test_idle_expiry_respects_inflight_qr_operation(
    qr_runtime, monkeypatch, operation
):
    monkeypatch.setattr(qr_mod, "_SESSION_TTL_SECONDS", 0.05)
    sid = (await qr_mod.start_qrcode_login())["session_id"]
    session = qr_mod._sessions[sid]
    started, release = asyncio.Event(), asyncio.Event()

    async def block(*args):
        started.set()
        await release.wait()
        return [{"name": "sessionid", "value": "ok"}]

    if operation == "refresh":
        monkeypatch.setattr(qr_mod, "_trigger_qr_refresh", block)
        monkeypatch.setattr(
            qr_mod, "_qr_fingerprint", AsyncMock(side_effect=["old", "new", "new"])
        )
        element = SimpleNamespace(screenshot=AsyncMock(return_value=b"refreshed"))
        monkeypatch.setattr(qr_mod, "_find_qr_element", AsyncMock(return_value=element))
        task = asyncio.create_task(refresh_qrcode_login(sid))
    else:
        session.page.url = qr_mod.DOUYIN_HOME
        session.context.cookies = block
        task = asyncio.create_task(poll_qrcode_login(sid))

    await asyncio.wait_for(started.wait(), 2)
    await asyncio.sleep(0.1)
    assert qr_mod._sessions[sid] is session and not session.closed
    release.set()
    await task
    if operation == "refresh":
        assert not session.closed
        await asyncio.wait_for(session.expiry_task, 2)
    assert sid not in qr_mod._sessions
    qr_runtime.context.close.assert_awaited_once()


async def test_start_and_close_qr_releases_private_browser_and_driver(qr_runtime):
    result = await qr_mod.start_qrcode_login()
    assert result["image_base64"] == "cG5n"
    qr_runtime.verify.assert_awaited_once()
    await close_qr_session(result["session_id"])
    await close_qr_session(result["session_id"])
    qr_runtime.context.close.assert_awaited_once()
    qr_runtime.browser.close.assert_awaited_once()
    qr_runtime.playwright.stop.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["late", "failure", "cancel"])
async def test_only_latest_start_can_register_its_browser(
    qr_runtime, monkeypatch, outcome
):
    started, finish = asyncio.Event(), asyncio.Event()
    old_browser = SimpleNamespace(close=AsyncMock())
    old_context = SimpleNamespace(
        browser=old_browser,
        close=AsyncMock(),
        new_page=AsyncMock(return_value=qr_runtime.page),
        add_init_script=AsyncMock(),
    )
    qr_runtime.playwright.chromium.launch_persistent_context.side_effect = [
        old_context,
        qr_runtime.context,
    ]

    async def find_code(page):
        if not started.is_set():
            started.set()
            await finish.wait()
            if outcome == "failure":
                raise DouyinQrcodeError("已中断")
        return SimpleNamespace(screenshot=AsyncMock(return_value=b"code"))

    monkeypatch.setattr(qr_mod, "_wait_for_qr_element", find_code)
    first = asyncio.create_task(qr_mod.start_qrcode_login())
    await asyncio.wait_for(started.wait(), 2)
    current = await qr_mod.start_qrcode_login()
    if outcome == "cancel":
        first.cancel()
    finish.set()
    with pytest.raises(
        asyncio.CancelledError if outcome == "cancel" else DouyinQrcodeError
    ):
        await first
    sid = current["session_id"]
    assert list(qr_mod._sessions) == [sid]
    assert qr_mod._sessions[sid].context is qr_runtime.context
    old_context.close.assert_awaited_once()
    old_browser.close.assert_awaited_once()
    qr_runtime.context.close.assert_not_awaited()
    await close_qr_session(sid)
    qr_runtime.context.close.assert_awaited_once()


async def test_qr_start_cleanup_failure_preserves_api_error_and_closes_driver(
    qr_runtime,
):
    qr_runtime.page.goto.side_effect = RuntimeError("navigation failed")
    qr_runtime.context.close.side_effect = RuntimeError("cleanup failed")
    with pytest.raises(DouyinQrcodeError, match="navigation failed"):
        await qr_mod.start_qrcode_login()
    qr_runtime.browser.close.assert_awaited_once()
    qr_runtime.playwright.stop.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_qr_start_keeps_other_clients_proxy_routes(
    qr_runtime, monkeypatch, outcome
):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://environment.invalid:8080")

    # 保留 HTTPX 的代理选择，仅替换最终传输，避免发送网络请求。
    def transport(*, proxy=None, **kwargs):
        route = proxy.url.host if proxy else "direct"
        return httpx.MockTransport(lambda request: httpx.Response(200, text=route))

    monkeypatch.setattr("httpx._client.AsyncHTTPTransport", transport)

    async def check_routes():
        async with (
            httpx.AsyncClient() as default,
            httpx.AsyncClient(proxy="http://explicit.invalid:8081") as explicit,
        ):
            url = "https://vision.invalid/"
            assert (await default.get(url)).text == "environment.invalid"
            assert (await explicit.get(url)).text == "explicit.invalid"

    entered, resume = asyncio.Event(), asyncio.Event()

    async def navigate(*args, **kwargs):
        entered.set()
        await resume.wait()
        if outcome == "failure":
            raise RuntimeError("navigation failed")

    qr_runtime.page.goto.side_effect = navigate
    await check_routes()
    task = asyncio.create_task(qr_mod.start_qrcode_login())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        launch = qr_runtime.playwright.chromium.launch_persistent_context
        assert "--no-proxy-server" in launch.await_args.kwargs["args"]
        await check_routes()
        if outcome == "cancel":
            task.cancel()
        resume.set()
        if outcome == "success":
            await close_qr_session((await task)["session_id"])
        else:
            error = asyncio.CancelledError if outcome == "cancel" else DouyinQrcodeError
            with pytest.raises(error):
                await task
        await check_routes()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stage", ["verify", "navigation"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_qr_start_failure_or_cancel_closes_all_resources(
    qr_runtime, monkeypatch, stage, cancel
):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    operation = qr_runtime.verify if stage == "verify" else qr_runtime.page.goto
    if cancel:
        entered = asyncio.Event()

        async def block(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        operation.side_effect = block
        task = asyncio.create_task(qr_mod.start_qrcode_login())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        operation.side_effect = RuntimeError("TLS policy or navigation failed")
        with pytest.raises(DouyinQrcodeError):
            await qr_mod.start_qrcode_login()
    qr_runtime.context.close.assert_awaited_once()
    qr_runtime.browser.close.assert_awaited_once()
    qr_runtime.playwright.stop.assert_awaited_once()
    assert not qr_mod._sessions
    import os

    assert os.environ["HTTPS_PROXY"] == "http://proxy.invalid:8080"
    if stage == "verify":
        qr_runtime.page.goto.assert_not_awaited()


@pytest.fixture
def isolated_qr_sessions(monkeypatch):
    """Isolate in-memory QR session maps for each test."""
    sessions: dict[str, DouyinQrSession] = {}
    deferred: dict[str, asyncio.Task] = {}
    monkeypatch.setattr(qr_mod, "_sessions", sessions)
    monkeypatch.setattr(qr_mod, "_deferred_close_tasks", deferred)
    monkeypatch.setattr(qr_mod, "_DEFERRED_CLOSE_SECONDS", 0.05)
    yield sessions, deferred
    for task in list(deferred.values()):
        task.cancel()


@pytest.mark.asyncio
async def test_poll_cancel_defers_close_then_reclaims_chromium(isolated_qr_sessions):
    """Tab close / client abort must not leave Chromium forever (PR #217 regression)."""
    sessions, deferred = isolated_qr_sessions
    session = _make_fake_session()
    sessions[session.session_id] = session

    task = asyncio.create_task(
        poll_qrcode_login(session.session_id, timeout_seconds=30)
    )
    # Allow poll to enter the sleep loop
    await asyncio.sleep(0)
    assert session.poll_active is True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.session_id in sessions
    assert session.closed is False
    assert session.session_id in deferred

    await asyncio.sleep(0.12)
    assert session.session_id not in sessions
    assert session.closed is True
    session.browser.close.assert_awaited()
    session.playwright.stop.assert_awaited()


@pytest.mark.asyncio
async def test_refresh_claim_cancels_deferred_close_after_poll_abort(
    isolated_qr_sessions, monkeypatch
):
    """Refresh after abort must keep the same Playwright session alive."""
    sessions, deferred = isolated_qr_sessions
    session = _make_fake_session()
    sessions[session.session_id] = session

    task = asyncio.create_task(
        poll_qrcode_login(session.session_id, timeout_seconds=30)
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.session_id in deferred
    epoch_after_cancel = session.epoch

    async def fake_trigger(_page):
        return None

    async def fake_find(_page):
        element = MagicMock()
        element.screenshot = AsyncMock(return_value=b"png-bytes")
        return element

    fp_calls = {"n": 0}

    async def fingerprint_then_new(_page):
        fp_calls["n"] += 1
        # 第 1 次：old_fp；之后：新码指纹，走同页刷新成功路径
        return "fp-old" if fp_calls["n"] == 1 else "fp-new"

    monkeypatch.setattr(qr_mod, "_trigger_qr_refresh", fake_trigger)
    monkeypatch.setattr(qr_mod, "_qr_fingerprint", fingerprint_then_new)
    monkeypatch.setattr(qr_mod, "_find_qr_element", fake_find)

    result = await refresh_qrcode_login(session.session_id)
    assert result["session_id"] == session.session_id
    assert result["image_base64"]
    assert session.epoch > epoch_after_cancel
    assert session.session_id in sessions
    assert session.closed is False

    await asyncio.sleep(0.12)
    # Deferred close from abort must not fire after refresh claimed the session
    assert session.session_id in sessions
    assert session.closed is False
    await close_qr_session(session.session_id)


@pytest.mark.asyncio
async def test_poll_abort_after_refresh_claim_does_not_arm_deferred_close(
    isolated_qr_sessions, monkeypatch
):
    """Refresh claimed first: aborted poll must not schedule deferred on that epoch.

    Concrete trigger: user clicks refresh → frontend aborts poll while refresh API
    already bumped epoch. Buggy poll CancelledError used *current* epoch, so a
    slow refresh (goto fallback can exceed deferred delay) lost Chromium mid-flight.
    """
    sessions, deferred = isolated_qr_sessions
    session = _make_fake_session()
    sessions[session.session_id] = session

    entered = asyncio.Event()
    release = asyncio.Event()

    async def cookies_block():
        entered.set()
        await release.wait()
        return []

    session.context.cookies = AsyncMock(side_effect=cookies_block)
    session.page.wait_for_timeout = AsyncMock()
    session.page.goto = AsyncMock()

    poll_task = asyncio.create_task(
        poll_qrcode_login(session.session_id, timeout_seconds=30)
    )
    await entered.wait()
    epoch_during_poll = session.epoch
    assert session.poll_active is True

    refresh_hold = asyncio.Event()

    async def slow_trigger(_page):
        await refresh_hold.wait()

    monkeypatch.setattr(qr_mod, "_trigger_qr_refresh", slow_trigger)
    monkeypatch.setattr(qr_mod, "_qr_fingerprint", AsyncMock(return_value="fp-old"))
    monkeypatch.setattr(qr_mod, "_find_qr_element", AsyncMock(return_value=None))
    monkeypatch.setattr(qr_mod, "_wait_for_qr_element", AsyncMock(return_value=None))

    refresh_task = asyncio.create_task(refresh_qrcode_login(session.session_id))
    # refresh 先认领（bump epoch），再等 poll_active
    for _ in range(50):
        if session.epoch > epoch_during_poll:
            break
        await asyncio.sleep(0.01)
    assert session.epoch > epoch_during_poll

    poll_task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await poll_task

    # 修复后：不应再按 refresh 的 epoch 挂延迟关闭
    assert session.session_id not in deferred

    await asyncio.sleep(0.12)
    assert session.session_id in sessions
    assert session.closed is False

    assert session.poll_active is False

    refresh_hold.set()
    with pytest.raises(DouyinQrcodeError, match="刷新后未找到|重新获取"):
        await refresh_task
    # refresh 失败路径会自行挂上延迟清理，且旧 poll 不得留下 sticky poll_active
    assert session.poll_active is False
    assert session.session_id in deferred

    await asyncio.sleep(0.12)
    assert session.session_id not in sessions
    assert session.closed is True
    session.browser.close.assert_awaited()


@pytest.mark.parametrize("late_result", ["success", "timeout"])
async def test_stale_poll_cannot_publish_or_close_new_poll(
    isolated_qr_sessions, monkeypatch, late_result
):
    sessions, _ = isolated_qr_sessions
    session = _make_fake_session()
    sid = session.session_id
    sessions[sid] = session
    first, second = asyncio.Event(), asyncio.Event()
    release_first, release_second = asyncio.Event(), asyncio.Event()

    async def wait_for_login(current, epoch, timeout):
        if epoch == 1:
            first.set()
            await release_first.wait()
            if late_result == "timeout":
                raise DouyinQrcodeError("二维码已超时")
            return "old"
        second.set()
        await release_second.wait()
        return "new"

    monkeypatch.setattr(qr_mod, "_wait_for_login", wait_for_login)
    old = asyncio.create_task(poll_qrcode_login(sid))
    await first.wait()
    new = asyncio.create_task(poll_qrcode_login(sid))
    await second.wait()
    release_first.set()
    with pytest.raises(DouyinQrcodeError, match="超时|失效"):
        await old
    assert sessions[sid] is session and session.poll_active
    session.browser.close.assert_not_awaited()
    release_second.set()
    assert await new == "new"
    assert sid not in sessions
    session.browser.close.assert_awaited_once()


async def test_poll_cookie_arriving_during_refresh_is_rejected(
    isolated_qr_sessions, monkeypatch
):
    sessions, _ = isolated_qr_sessions
    session = _make_fake_session()
    sid = session.session_id
    sessions[sid] = session
    started = asyncio.Event()
    release = asyncio.Event()

    async def late_cookies():
        started.set()
        await release.wait()
        return [{"name": "sessionid", "value": "old"}]

    session.context.cookies.side_effect = late_cookies
    monkeypatch.setattr(qr_mod, "_trigger_qr_refresh", AsyncMock())
    monkeypatch.setattr(
        qr_mod, "_qr_fingerprint", AsyncMock(side_effect=["old", "new", "new"])
    )
    element = SimpleNamespace(screenshot=AsyncMock(return_value=b"refreshed"))
    monkeypatch.setattr(qr_mod, "_find_qr_element", AsyncMock(return_value=element))
    poll = asyncio.create_task(poll_qrcode_login(sid))
    await started.wait()
    refresh = asyncio.create_task(refresh_qrcode_login(sid))
    await asyncio.sleep(0)
    assert session.epoch == 2
    release.set()
    with pytest.raises(DouyinQrcodeError, match="失效"):
        await poll
    assert (await refresh)["session_id"] == sid
    assert not session.closed and not session.poll_active
    await close_qr_session(sid)
