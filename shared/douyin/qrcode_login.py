"""Douyin web QR login via Playwright (flow adapted from douyin_parse).

Unlike Bilibili TV login (pure HTTP passport API), Douyin has no stable
public QR auth API here. We open www.douyin.com/user/self headless
(lighter than the recommend feed), trigger the official scan-login panel,
screenshot the QR image, then poll browser cookies for ``sessionid``.
"""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from nonebot.log import logger

from shared.security.browser import create_browser_context
from shared.security.playwright import configure_playwright_tls

try:
    from playwright.async_api import Browser, BrowserContext, Page, async_playwright
except Exception:  # pragma: no cover - optional at import time
    Browser = Any  # type: ignore[misc, assignment]
    BrowserContext = Any  # type: ignore[misc, assignment]
    Page = Any  # type: ignore[misc, assignment]
    async_playwright = None  # type: ignore[assignment]

# 个人页比推荐首页少拉 feed / 视频资源，扫码登录足够
DOUYIN_HOME = "https://www.douyin.com/user/self"
DOUYIN_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)

# 2026-08 实测抖音登录弹窗：容器 .XI37I0dP > img.RhjdbXj8[aria-label=二维码]
# （data:image/png；中心带抖音 logo）。哈希 class 可能再变，故保留语义/旧选择器兜底。
QR_SELECTORS = (
    ".XI37I0dP img",
    "img.RhjdbXj8",
    ".XI37I0dP",
    "img[aria-label*='二维码']",
    ".qrcode-img img",
    "img[src^='data:image/png;base64']",
    "img[src*='qrcode']",
    "img[src*='qr']",
    "img[alt*='二维码']",
    "[class*=qrcode] img",
)

_SESSION_TTL_SECONDS = 180
_QR_WAIT_SECONDS = 35
_POLL_DEFAULT_SECONDS = 120
# poll 被 abort 时先保留 Chromium，供同会话 refresh 接手；无人认领则延迟关闭，
# 避免标签页直接关闭时 CancelledError 把会话永久挂起。
_DEFERRED_CLOSE_SECONDS = 15.0


class DouyinQrcodeError(Exception):
    """QR login failed."""


def _browser_error(stage: str, exc: Exception) -> DouyinQrcodeError:
    # Playwright 异常可能带有跳转 URL、页面正文或浏览器启动参数。
    reference = uuid.uuid4().hex[:12]
    logger.error(
        "抖音扫码失败 阶段={} 类型={} 编号={}", stage, type(exc).__name__, reference
    )
    return DouyinQrcodeError(f"抖音扫码遇到浏览器错误，请重试。错误编号 {reference}")


@dataclass
class DouyinQrSession:
    session_id: str
    image_base64: str
    playwright: Any
    browser: Any
    context: Any
    page: Any
    created_at: float = field(default_factory=time.monotonic)
    closed: bool = False
    # 被 refresh / 新一轮 poll / cancel 认领时递增，使未完成的延迟关闭失效
    epoch: int = 0
    # 仅由 poll 递增；用于识别哪一轮 poll 拥有 poll_active（与 epoch 分离，
    # 避免 refresh bump epoch 后旧 poll 无法清除 active，拖死延迟清理）
    poll_ticket: int = 0
    poll_active: bool = False
    resources: AsyncExitStack | None = None
    expiry_task: asyncio.Task[None] | None = None
    refreshing: int = 0


_sessions: dict[str, DouyinQrSession] = {}
_deferred_close_tasks: dict[str, asyncio.Task] = {}
_lock = asyncio.Lock()
_start_generation = 0


def cookies_to_header(cookies: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if name and value is not None:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def has_valid_login_cookie(cookies: list[dict[str, Any]]) -> bool:
    return any(
        cookie.get("name") == "sessionid" and cookie.get("value") for cookie in cookies
    )


def is_logged_in_url(url: str) -> bool:
    lower = (url or "").lower()
    if "douyin.com" not in lower:
        return False
    return not any(token in lower for token in ("passport", "/login", "/auth"))


async def _open_login_panel(page: Page) -> None:
    clicked = False
    for fn in (
        lambda: page.click("#login-panel-new", timeout=3000),
        lambda: page.locator("[id*='login-panel'], [id*='login-pannel']").first.click(
            timeout=2000
        ),
        lambda: page.get_by_role("button", name="登录").first.click(timeout=2000),
    ):
        try:
            await fn()
            clicked = True
            break
        except Exception:
            continue
    if clicked:
        await page.wait_for_timeout(1500)

    for text in ("扫码登录", "二维码登录", "二维码"):
        try:
            await page.get_by_text(text, exact=False).first.click(timeout=1500)
            await page.wait_for_timeout(800)
            return
        except Exception:
            continue


async def _prefer_qr_img(element) -> object:
    """If the hit is the hashed wrapper, prefer the inner QR <img>."""
    try:
        tag = await element.evaluate("el => el.tagName")
    except Exception:
        return element
    if tag != "DIV":
        return element
    try:
        inner = await element.query_selector(
            "img[aria-label*='二维码'], img.RhjdbXj8, img[src^='data:image/png']"
        )
        if not inner:
            return element
        box = await inner.bounding_box()
        if box and box.get("width", 0) >= 100 and box.get("height", 0) >= 100:
            return inner
    except Exception:
        pass
    return element


async def _find_qr_element(page: Page):
    scopes = [page, *page.frames]
    for scope in scopes:
        for selector in QR_SELECTORS:
            try:
                element = await scope.query_selector(selector)
                if not element:
                    continue
                box = await element.bounding_box()
                if box and box.get("width", 0) >= 100 and box.get("height", 0) >= 100:
                    return await _prefer_qr_img(element)
            except Exception:
                continue
    return None


async def _wait_for_qr_element(page: Page, *, timeout_sec: int = _QR_WAIT_SECONDS):
    deadline = time.monotonic() + timeout_sec
    opened = False
    last_open_retry = 0.0
    while time.monotonic() < deadline:
        element = await _find_qr_element(page)
        if element:
            return element
        now = time.monotonic()
        if not opened:
            await _open_login_panel(page)
            opened = True
            last_open_retry = now
        elif now - last_open_retry >= 8:
            await _open_login_panel(page)
            last_open_retry = now
        await page.wait_for_timeout(500)
    return None


async def _extract_login_cookies(context: BrowserContext, page: Page) -> str | None:
    cookies = await context.cookies()
    if has_valid_login_cookie(cookies):
        return cookies_to_header(cookies)

    try:
        await page.goto(DOUYIN_HOME, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(2000)
    except Exception:
        pass

    cookies = await context.cookies()
    if has_valid_login_cookie(cookies):
        return cookies_to_header(cookies)
    return None


def _cancel_deferred_close(session_id: str) -> None:
    task = _deferred_close_tasks.pop(session_id, None)
    if task is not None and not task.done():
        task.cancel()


def _bump_session_epoch(session: DouyinQrSession) -> int:
    session.epoch += 1
    return session.epoch


async def _deferred_close_session(session_id: str, epoch: int, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    async with _lock:
        session = _sessions.get(session_id)
        if session is None or session.epoch != epoch or session.poll_active:
            _deferred_close_tasks.pop(session_id, None)
            return
        _sessions.pop(session_id, None)
        _deferred_close_tasks.pop(session_id, None)
    logger.info("抖音扫码会话延迟清理 session_id={}", session_id[:8])
    await _close_session(session)


def _schedule_deferred_close(session_id: str, epoch: int) -> None:
    _cancel_deferred_close(session_id)
    _deferred_close_tasks[session_id] = asyncio.create_task(
        _deferred_close_session(session_id, epoch, _DEFERRED_CLOSE_SECONDS),
        name=f"douyin-qr-deferred-close-{session_id[:8]}",
    )


async def close_qr_session(session_id: str) -> None:
    async with _lock:
        session = _sessions.pop(session_id, None)
        _cancel_deferred_close(session_id)
    if session is None:
        return
    await _close_session(session)


async def _close_session(session: DouyinQrSession) -> None:
    if session.closed:
        return
    session.closed = True
    task, session.expiry_task = session.expiry_task, None
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    if session.resources is not None:
        try:
            await session.resources.aclose()
        except Exception as exc:
            logger.debug("关闭抖音扫码会话失败 类型={}", type(exc).__name__)
        return
    for closer in (
        getattr(session.browser, "close", None),
        getattr(session.playwright, "stop", None),
    ):
        if closer is None:
            continue
        try:
            await closer()
        except Exception as exc:
            logger.debug("关闭抖音扫码会话失败 类型={}", type(exc).__name__)


async def _expire_idle_session(session: DouyinQrSession) -> None:
    """Reclaim even if the client never starts polling or explicitly cancels."""
    sid = session.session_id
    while True:
        remaining = session.created_at + _SESSION_TTL_SECONDS - time.monotonic()
        await asyncio.sleep(max(0, remaining))
        async with _lock:
            if _sessions.get(sid) is not session or session.closed:
                return
            now = time.monotonic()
            if session.poll_active or session.refreshing:
                session.created_at = now
                continue
            if now - session.created_at < _SESSION_TTL_SECONDS:
                continue
            _sessions.pop(sid)
            _cancel_deferred_close(sid)
        await _close_session(session)
        return


async def _cleanup_stale_sessions_locked() -> None:
    now = time.monotonic()
    stale = [
        sid
        for sid, session in _sessions.items()
        if now - session.created_at > _SESSION_TTL_SECONDS
    ]
    for sid in stale:
        _cancel_deferred_close(sid)
        session = _sessions.pop(sid, None)
        if session is not None:
            await _close_session(session)


async def start_qrcode_login() -> dict[str, str]:
    """Launch headless Chromium, capture Douyin login QR.

    Returns ``{"session_id", "image_base64"}``.
    """
    global _start_generation
    if async_playwright is None:
        raise DouyinQrcodeError(
            "未安装 Playwright，请在项目环境运行 python scripts/secure_pip.py install -r requirements.txt，"
            "再运行 python scripts/playwright_install.py install --no-shell chromium"
        )

    resources = AsyncExitStack()
    stage = "清理旧会话"
    try:
        async with _lock:
            # 浏览器启动在锁外进行。仅最后一次请求有权发布二维码。
            _start_generation += 1
            generation = _start_generation
            await _cleanup_stale_sessions_locked()
            # 同时只保留一个扫码会话，避免堆积 Chromium
            for sid in list(_sessions):
                _cancel_deferred_close(sid)
                old = _sessions.pop(sid)
                await _close_session(old)

        stage = "启动 Playwright"
        configure_playwright_tls()
        manager = async_playwright()
        resources.push_async_callback(manager.__aexit__)
        playwright = await manager.start()
        stage = "启动 Chromium"
        context, browser_resources = await create_browser_context(
            playwright,
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-proxy-server",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
            handle_sigint=False,
            handle_sigterm=False,
            handle_sighup=False,
            viewport={"width": 1280, "height": 800},
            user_agent=DOUYIN_UA,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        resources.push_async_callback(browser_resources.aclose)
        stage = "加载登录页"
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = await context.new_page()
        await page.goto(DOUYIN_HOME, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(1500)

        stage = "获取二维码"
        element = await _wait_for_qr_element(page)
        if element is None:
            raise DouyinQrcodeError("未找到二维码，请确认网络正常且页面未被拦截")

        png = await element.screenshot()
        image_base64 = base64.b64encode(png).decode("ascii")
        session_id = uuid.uuid4().hex
        session = DouyinQrSession(
            session_id=session_id,
            image_base64=image_base64,
            playwright=playwright,
            browser=context.browser,
            context=context,
            page=page,
        )
        async with _lock:
            if generation != _start_generation:
                raise DouyinQrcodeError("已有更新的扫码请求，请使用最新二维码")
            _sessions[session_id] = session
            session.resources = resources.pop_all()
            session.expiry_task = asyncio.create_task(
                _expire_idle_session(session), name=f"douyin-qr-expiry-{session_id[:8]}"
            )
        logger.info("抖音扫码会话已创建 session_id={}", session_id[:8])
        return {"session_id": session_id, "image_base64": image_base64}
    except DouyinQrcodeError:
        raise
    except Exception as exc:
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg.lower():
            logger.error("抖音扫码无法启动，未安装 Playwright 浏览器")
            raise DouyinQrcodeError(
                "未安装 Playwright 浏览器，请在项目环境执行: "
                "./.venv/bin/python scripts/playwright_install.py install --no-shell chromium"
            ) from None
        raise _browser_error(stage, exc) from None
    finally:
        try:
            await resources.aclose()
        except Exception as exc:
            logger.debug("关闭抖音扫码启动资源失败 类型={}", type(exc).__name__)


async def _qr_fingerprint(page: Page) -> str | None:
    element = await _find_qr_element(page)
    if element is None:
        return None
    try:
        return await element.evaluate(
            "el => el.getAttribute('src') || el.outerHTML.slice(0, 120)"
        )
    except Exception:
        return None


async def _trigger_qr_refresh(page: Page) -> None:
    """Best-effort UI refresh without restarting Chromium."""
    for text in ("点击刷新", "刷新二维码", "刷新"):
        try:
            await page.get_by_text(text, exact=False).first.click(timeout=1200)
            await page.wait_for_timeout(600)
            return
        except Exception:
            continue
    for selector in (".XI37I0dP", "img.RhjdbXj8", "img[aria-label*='二维码']"):
        try:
            await page.locator(selector).first.click(timeout=1200, force=True)
            await page.wait_for_timeout(600)
            return
        except Exception:
            continue
    await _open_login_panel(page)


async def refresh_qrcode_login(session_id: str) -> dict[str, str]:
    """Refresh QR on an existing Playwright session (no browser relaunch)."""
    sid = (session_id or "").strip()
    if not sid:
        raise DouyinQrcodeError("缺少 session_id，请重新获取二维码")

    async with _lock:
        session = _sessions.get(sid)
        if session is None:
            raise DouyinQrcodeError("二维码会话不存在或已过期，请重新获取")
        if not session.closed and session.page is not None:
            # 认领会话：使 poll abort 触发的延迟关闭失效
            _bump_session_epoch(session)
            session.created_at = time.monotonic()
            _cancel_deferred_close(sid)
    if session.closed or session.page is None:
        await close_qr_session(sid)
        raise DouyinQrcodeError("二维码会话已关闭，请重新获取")

    page = session.page
    claimed_epoch = session.epoch
    session.refreshing += 1
    succeeded = False
    try:
        # 等待被 abort 的 poll 退出，避免与 refresh 并发操作同一 Page
        wait_deadline = time.monotonic() + 3
        while session.poll_active and time.monotonic() < wait_deadline:
            await asyncio.sleep(0.05)

        old_fp = await _qr_fingerprint(page)
        await _trigger_qr_refresh(page)

        element = None
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            element = await _find_qr_element(page)
            if element is not None:
                fp = await _qr_fingerprint(page)
                if fp and fp != old_fp:
                    break
            await page.wait_for_timeout(400)
        else:
            element = None

        if element is None or (
            old_fp is not None and await _qr_fingerprint(page) == old_fp
        ):
            # 同页点刷新无效时：不杀浏览器，重进 /user/self 登录弹窗拿新码
            try:
                await page.goto(
                    DOUYIN_HOME, wait_until="domcontentloaded", timeout=30000
                )
                await page.wait_for_timeout(1000)
            except Exception as exc:
                logger.debug("刷新二维码时重载入口页失败 类型={}", type(exc).__name__)
            element = await _wait_for_qr_element(page, timeout_sec=20)

        if element is None:
            raise DouyinQrcodeError("刷新后未找到二维码，请重新获取")

        png = await element.screenshot()
        image_base64 = base64.b64encode(png).decode("ascii")
        session.image_base64 = image_base64
        session.created_at = time.monotonic()
        succeeded = True
        logger.info("抖音扫码二维码已刷新 session_id={}", sid[:8])
        return {"session_id": sid, "image_base64": image_base64}
    except DouyinQrcodeError:
        raise
    except Exception as exc:
        raise _browser_error("刷新二维码", exc) from None
    finally:
        session.refreshing -= 1
        if not succeeded:
            # refresh 失败/取消且客户端可能已断开：重新挂上延迟清理，避免 Chromium 常驻
            async with _lock:
                live = _sessions.get(sid)
                if live is not None and live.epoch == claimed_epoch:
                    _schedule_deferred_close(sid, claimed_epoch)


async def poll_qrcode_login(
    session_id: str,
    *,
    timeout_seconds: int = _POLL_DEFAULT_SECONDS,
) -> str:
    """Poll until Douyin App confirms login. Returns cookie header string."""
    sid = (session_id or "").strip()
    if not sid:
        raise DouyinQrcodeError("缺少 session_id，请重新获取二维码")

    poll_epoch = -1
    poll_ticket = -1
    async with _lock:
        session = _sessions.get(sid)
        if session is not None and not session.closed:
            # 新一轮 poll 认领会话（例如 refresh 之后），取消断开时挂起的延迟关闭
            poll_epoch = _bump_session_epoch(session)
            session.poll_ticket += 1
            poll_ticket = session.poll_ticket
            _cancel_deferred_close(sid)
            session.poll_active = True
            session.created_at = time.monotonic()
    if session is None:
        raise DouyinQrcodeError("二维码会话不存在或已过期，请重新获取")

    if session.closed or session.page is None or session.context is None:
        await close_qr_session(sid)
        raise DouyinQrcodeError("二维码会话已关闭，请重新获取")

    cancelled = False
    try:
        header = await _wait_for_login(session, poll_epoch, timeout_seconds)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as exc:
        # 手动换号或取消会关闭正在查询 Cookie 的页面。
        if _sessions.get(sid) is not session or session.epoch != poll_epoch:
            raise DouyinQrcodeError("扫码请求已失效，请使用最新二维码") from None
        if isinstance(exc, DouyinQrcodeError):
            raise
        raise _browser_error("等待扫码确认", exc) from None
    finally:
        async with _lock:
            live = _sessions.get(sid)
            # 刷新也会改变 epoch，但只有后续轮询能接管 poll_active。
            owns_poll = live is session and session.poll_ticket == poll_ticket
            if owns_poll:
                session.poll_active = False
            current = owns_poll and session.epoch == poll_epoch
            if current:
                if cancelled:
                    _schedule_deferred_close(sid, poll_epoch)
                else:
                    _sessions.pop(sid)
                    _cancel_deferred_close(sid)
        if current and not cancelled:
            await _close_session(session)

    if not current:
        raise DouyinQrcodeError("扫码请求已失效，请使用最新二维码")
    return header


async def _wait_for_login(
    session: DouyinQrSession, epoch: int, timeout_seconds: int
) -> str:
    sid = session.session_id
    page = session.page
    context = session.context
    start_url = page.url
    for i in range(max(1, int(timeout_seconds))):
        if session.epoch != epoch or session.closed:
            raise DouyinQrcodeError("扫码请求已失效，请使用最新二维码")
        cookies = await context.cookies()
        if has_valid_login_cookie(cookies):
            cookie_header = await _extract_login_cookies(context, page)
            if cookie_header:
                return cookie_header

        current_url = page.url
        if is_logged_in_url(current_url) and current_url != start_url:
            cookie_header = await _extract_login_cookies(context, page)
            if cookie_header:
                return cookie_header

        try:
            text = await page.inner_text("body")
            if any(k in text for k in ("登录成功", "已登录", "登录完成")):
                cookie_header = await _extract_login_cookies(context, page)
                if cookie_header:
                    return cookie_header
        except Exception:
            pass

        if i % 15 == 0:
            logger.debug("抖音扫码等待中 session={} tick={}", sid[:8], i)
        await asyncio.sleep(1)

    raise DouyinQrcodeError("二维码已超时，请重新获取（扫码后需在手机上确认）")
