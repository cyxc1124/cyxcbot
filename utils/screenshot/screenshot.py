"""
动态截图功能模块
负责获取 B 站动态/opus 页面的网页截图
"""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from io import BytesIO
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from nonebot.log import logger
from PIL import Image

from shared.security.browser import create_browser_context
from shared.security.playwright import configure_playwright_tls
from utils.bilibili_api.config import BilibiliConfig

try:
    from playwright.async_api import (
        BrowserContext,
        ElementHandle,
        Page,
        async_playwright,
    )
    from playwright_stealth import Stealth

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# 截图根节点（_find_dynamic_card）：按优先级 query_selector，命中第一个即 element.screenshot()。
# .bili-opus-view  — opus 详情页内层视图（https://www.bilibili.com/opus/{id}）
# .bili-dyn-item   — 空间动态页单条动态（https://space.bilibili.com/{uid}/dynamic）；
#                    t.bilibili.com/{id} 旧版动态页亦用此选择器，勿用 .bili-dyn-item__main
# .opus-detail    — opus 详情页整体容器（https://www.bilibili.com/opus/{id}）
DYNAMIC_CARD_SELECTORS: List[str] = [
    ".bili-opus-view",
    ".bili-dyn-item",
    ".opus-detail",
]

# 页面就绪等待（_wait_for_dynamic_content）：wait_for_selector(..., visible)，等内容渲染完再定位截图节点。
# 与 DYNAMIC_CARD_SELECTORS 共用同一列表，等的和截的是同一批 DOM。
DYNAMIC_CONTENT_WAIT_SELECTORS: List[str] = DYNAMIC_CARD_SELECTORS

# 普通动态 opus 就绪：.bili-opus-view 首子为 .opus-module-author 或 .opus-module-title 即可截图，
# 其余（如 opus-module-top 头图类，author 不在首位）才 fallback t.bilibili.com。
# 专栏（DYNAMIC_TYPE_ARTICLE）常以头图/封面为首子，不套用该首子约束，有 .bili-opus-view 即截图。
# 校准样例（SSR firstElementChild）：
#   opus/1216804195345104902 → opus-module-author → 不 fallback
#   opus/1219265340446343192 → opus-module-title  → 不 fallback（带标题图文动态，issue #119）
#   opus/1217399988918681625 → opus-module-top     → fallback（头图类普通动态，author 不在首位）
OPUS_READY_FIRST_CHILD_SELECTOR = (
    ".bili-opus-view > .opus-module-author:first-child, "
    ".bili-opus-view > .opus-module-title:first-child"
)
# 专栏半加载等待：任意 opus-module 子节点出现即可
OPUS_ARTICLE_ANY_MODULE_SELECTOR = ".bili-opus-view > [class*='opus-module-']"

# 只取 .bili-opus-view 首子节点的 class，判定统一交给 _opus_view_first_child_is_ready。
# 返回 None = 无 .bili-opus-view；'' = view 已出现但子节点尚未渲染（半加载）。
_OPUS_VIEW_FIRST_CHILD_CLASS_JS = """() => {
  const view = document.querySelector('.bili-opus-view');
  if (!view) return null;
  const first = view.firstElementChild;
  return first ? [...first.classList].join(' ') : '';
}"""


def _opus_view_first_child_is_ready(first_child_class: str) -> bool:
    """首子为 author/title 则就绪；opus-module-top（头图）或空（未渲染）应 fallback。"""
    if not first_child_class:
        return False
    classes = first_child_class.split()
    if "opus-module-author" in classes or "opus-module-title" in classes:
        return True
    return not any(c.startswith("opus-module-") for c in classes)


def _is_dynamic_not_found_url(url: str) -> bool:
    """不存在/已删除动态的重定向落点：t.bilibili.com/0（空动态 id）或 www.bilibili.com/404。

    用最终路径精确匹配，避免 id 含 "404" 的正常动态被子串误判。
    """
    return urlparse(url).path.strip("/") in ("0", "404")


# 展开卡片时解除内部子节点高度/overflow 限制；含 __main 等子区域，不作为截图根节点。
DYNAMIC_UNCLIP_SELECTORS = (
    ".bili-opus-view, .opus-detail, .opus-module-content, .opus-module, "
    ".bili-dyn-item, .bili-dyn-item__main, .bili-dyn-content, "
    ".bili-dyn-content__text, .bili-dyn-item__body"
)


class Notfound(Exception):
    """动态确实不存在（所有候选 URL 均返回/跳转到 404）。"""

    pass


class ScreenshotLoadError(Exception):
    """动态页面加载/渲染失败：动态可能存在，多为网络超时、内容未渲染或登录墙等瞬时问题。"""

    pass


_PREPARE_DYNAMIC_CARD_JS = """(el) => {
  const clickExpand = (root) => {
    root.querySelectorAll('span, div, button, a').forEach((node) => {
      const text = (node.textContent || '').trim();
      if (text === '展开' || text === '查看全文' || text === '全文') {
        node.click();
      }
    });
  };
  clickExpand(el);

  const unclip = (node) => {
    if (!(node instanceof HTMLElement)) return;
    node.style.overflow = 'visible';
    node.style.maxHeight = 'none';
    node.style.height = 'auto';
  };
  unclip(el);
  el.querySelectorAll(
    '__UNCLIP_SELECTORS__'
  ).forEach(unclip);

  el.querySelectorAll('img').forEach((img) => {
    const lazySrc =
      img.getAttribute('data-src') ||
      img.getAttribute('data-original') ||
      img.getAttribute('lazy-src');
    if (lazySrc && (!img.src || img.src.startsWith('data:'))) {
      img.src = lazySrc;
    }
  });
}"""

_PREPARE_DYNAMIC_CARD_JS = _PREPARE_DYNAMIC_CARD_JS.replace(
    "__UNCLIP_SELECTORS__", DYNAMIC_UNCLIP_SELECTORS
)

_LOAD_LAZY_IMAGES_JS = """async (el) => {
  const imgs = Array.from(el.querySelectorAll('img'));
  for (const img of imgs) {
    img.scrollIntoView({ block: 'center', behavior: 'instant' });
    await new Promise((resolve) => setTimeout(resolve, 120));
  }
  await Promise.all(
    imgs.map(
      (img) =>
        new Promise((resolve) => {
          if (img.complete && img.naturalHeight > 0) {
            resolve(true);
            return;
          }
          const done = () => resolve(true);
          img.addEventListener('load', done, { once: true });
          img.addEventListener('error', done, { once: true });
          setTimeout(done, 2500);
        })
    )
  );
  window.scrollTo(0, 0);
}"""

_MEASURE_ELEMENT_JS = """(el) => {
  const rect = el.getBoundingClientRect();
  return {
    x: rect.x + window.scrollX,
    y: rect.y + window.scrollY,
    width: Math.ceil(Math.max(rect.width, el.offsetWidth, el.scrollWidth)),
    height: Math.ceil(Math.max(rect.height, el.offsetHeight, el.scrollHeight)),
  };
}"""

MAX_DYNAMIC_SCREENSHOT_HEIGHT = 20000
_NETWORK_IDLE_TIMEOUT_MS = 2500
_MIN_TILE_OVERLAP = 96


def _repeat_offset(rows: Image.Image) -> int | None:
    """找出整条抽样带的最短重复周期，忽略纯色留白和过窄的重叠。"""
    data = rows.tobytes()
    stride = len(data) // rows.height
    prefix = data[: _MIN_TILE_OVERLAP * stride]
    if prefix == data[:stride] * _MIN_TILE_OVERLAP:
        return None
    # 标题可能在正文中再次出现，继续寻找完整周期。限制密集纹理的扫描次数。
    start = len(prefix)
    for _ in range(8):
        offset = data.find(prefix, start)
        if offset < 0:
            return None
        if offset % stride == 0 and data.startswith(data[offset:]):
            return offset // stride
        start = offset + 1
    return None


def _matches_shift(image: Image.Image, dx: int, dy: int) -> bool:
    # 分段核对所有重叠像素，避免同时复制多份长专栏截图。
    width = image.width - dx
    height = image.height - dy
    for top in range(0, height, 256):
        bottom = min(top + 256, height)
        if image.crop((0, top, width, bottom)) != image.crop(
            (dx, top + dy, image.width, bottom + dy)
        ):
            return False
    return True


def _is_tiled_screenshot(png: bytes) -> bool:
    """Chromium 有时会将偏小的位图从左上角平铺到请求尺寸，PNG 尺寸仍然正确。"""
    with Image.open(BytesIO(png)) as image:
        # 只在垂直于待测方向的轴上抽样，保留奇数周期和末尾不足一块的重复。
        columns = image.resize((image.width, 32), Image.Resampling.NEAREST)
        dx = _repeat_offset(columns.transpose(Image.Transpose.TRANSPOSE))
        if dx and _matches_shift(image, dx, 0):
            return True
        rows = image.resize((32, image.height), Image.Resampling.NEAREST)
        dy = _repeat_offset(rows)
        return bool(dy and _matches_shift(image, 0, dy))


def _parse_cookie_string(cookie_str: str) -> list:
    """将Cookie字符串解析为Playwright所需的Cookie列表"""
    cookies = []
    for item in cookie_str.split("; "):
        if "=" in item:
            name, value = item.split("=", 1)
            cookies.append(
                {
                    "name": name.strip(),
                    "value": value.strip(),
                    "domain": ".bilibili.com",
                    "path": "/",
                }
            )
    return cookies


async def _init_browser(
    *, cookie_str: str, proxy=None, **kwargs
) -> tuple[BrowserContext, AsyncExitStack]:
    """初始化浏览器 - 最佳实践配置"""
    logger.info("初始化Playwright浏览器")

    # 优化的浏览器启动参数
    browser_args = [
        "--no-sandbox",  # 禁用沙盒（Docker环境必需）
        "--disable-setuid-sandbox",  # 禁用setuid沙盒
        "--disable-dev-shm-usage",  # 禁用/dev/shm使用
        "--disable-accelerated-2d-canvas",  # 禁用硬件加速画布
        "--no-first-run",  # 跳过首次运行设置
        "--no-zygote",  # 禁用zygote进程
        "--disable-gpu",  # 禁用GPU硬件加速
        "--disable-web-security",  # 禁用同源策略（如果需要）
        "--disable-features=VizDisplayCompositor",  # 禁用显示合成器
        #'--disable-extensions',            # 禁用扩展
        #'--disable-plugins',               # 禁用插件
        #'--disable-images',                # 不加载图片（可选，加快加载）
        #'--disable-javascript',            # 不执行JS（但我们需要JS，所以不加）
        "--disable-background-timer-throttling",  # 禁用后台定时器限制
        "--disable-backgrounding-occluded-windows",  # 禁用后台窗口限制
        "--disable-renderer-backgrounding",  # 禁用渲染器后台化
    ]

    async with AsyncExitStack() as resources:
        configure_playwright_tls()
        playwright_manager = async_playwright()
        # start() 被取消时也须停止已经启动的 driver。
        resources.push_async_callback(playwright_manager.__aexit__)
        playwright = await playwright_manager.start()
        context, browser_resources = await create_browser_context(
            playwright,
            headless=True,
            args=browser_args,
            proxy={"server": proxy} if proxy else None,
            # 内存和性能优化
            handle_sigint=False,
            handle_sigterm=False,
            handle_sighup=False,
            # 高分辨率视口设置
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
            # 高质量渲染设置
            bypass_csp=True,  # 绕过内容安全策略
            # 禁用不必要的资源加载以提高性能
            permissions=[],  # 不授予任何权限
            # 高质量渲染选项
            device_scale_factor=2,  # 默认2倍缩放，提高清晰度
            is_mobile=False,  # PC模式
            has_touch=False,  # 非触摸设备
            **kwargs,
        )
        resources.push_async_callback(browser_resources.aclose)

        # 注入B站Cookie
        if cookie_str:
            cookies = _parse_cookie_string(cookie_str)
            await context.add_cookies(cookies)
            logger.info("已注入 {} 个B站Cookie", len(cookies))
        else:
            logger.warning("未登录 B 站，截图可能触发验证码")

        return context, resources.pop_all()


class DynamicScreenshot:
    """动态截图器"""

    def __init__(self):
        self.browser_context: Optional[BrowserContext] = None
        self._cookie_digest: bytes | None = None
        self._browser_resources = AsyncExitStack()
        self._lifecycle_lock = asyncio.Lock()

    async def init_browser(self):
        """初始化浏览器"""
        if not PLAYWRIGHT_AVAILABLE:
            logger.error("playwright不可用，无法初始化浏览器")
            return False

        async with self._lifecycle_lock:
            try:
                self.browser_context = None
                try:
                    await self._browser_resources.aclose()
                except Exception:
                    # 浏览器崩溃后旧资源可能无法正常关闭，不应阻止重建。
                    logger.opt(exception=True).warning("释放旧浏览器资源时出错")
                cookie = BilibiliConfig.get_bilibili_cookie()
                self.browser_context, self._browser_resources = await _init_browser(
                    cookie_str=cookie
                )
                if not self.browser_alive:
                    self.browser_context = None
                    await self._browser_resources.aclose()
                    raise RuntimeError("截图浏览器未连接")
                self._cookie_digest = sha256(cookie.encode()).digest()
                logger.info("动态截图服务已启动")
                return True
            except Exception:
                logger.opt(exception=True).error("浏览器初始化失败")
                return False

    @property
    def browser_alive(self) -> bool:
        """浏览器进程仍可用；被 OOM 杀掉后 browser_context 非空但已失效。"""
        context = self.browser_context
        if context is None:
            return False
        browser = getattr(context, "browser", None)
        return browser is None or browser.is_connected()

    @property
    def browser_ready(self) -> bool:
        """链接解析可单独启动浏览器，账号变更时不能依赖动态监控重启它。"""
        if not self.browser_alive:
            return False
        cookie = BilibiliConfig.get_bilibili_cookie()
        return self._cookie_digest == sha256(cookie.encode()).digest()

    async def close_browser(self):
        """关闭浏览器"""
        async with self._lifecycle_lock:
            try:
                self.browser_context = None
                self._cookie_digest = None
                await self._browser_resources.aclose()
                logger.info("浏览器已关闭")
            except Exception:
                logger.opt(exception=True).warning("关闭浏览器时出错")

    async def _find_dynamic_card(self, page: Page) -> Optional[ElementHandle]:
        """按 DYNAMIC_CARD_SELECTORS 定位截图根节点。"""
        for selector in DYNAMIC_CARD_SELECTORS:
            try:
                card = await page.query_selector(selector)
                if card:
                    return card
            except Exception:
                continue
        return None

    async def _is_login_interstitial(self, page: Page) -> bool:
        return await page.evaluate(
            """() => {
                if (document.querySelector('.bili-opus-view, .bili-dyn-item, .opus-detail')) {
                    return false;
                }
                const text = document.body?.innerText || '';
                return text.includes('扫码登录') && text.includes('密码登录');
            }"""
        )

    async def _wait_for_dynamic_content(self, page: Page) -> bool:
        """按 DYNAMIC_CONTENT_WAIT_SELECTORS 等待动态内容可见。"""
        for selector in DYNAMIC_CONTENT_WAIT_SELECTORS:
            try:
                await page.wait_for_selector(selector, state="visible", timeout=8000)
                logger.debug("找到动态内容元素: {}", selector)
                return True
            except Exception:
                continue
        return False

    async def _is_opus_page_ready(
        self, page: Page, *, is_article: bool = False
    ) -> bool:
        """判断 opus 页是否可截图。

        普通动态：首子须为 .opus-module-author / .opus-module-title，否则 fallback。
        专栏：不强制首子类型，.bili-opus-view 有模块子节点即可。
        """
        first_class = await page.evaluate(_OPUS_VIEW_FIRST_CHILD_CLASS_JS)
        if first_class is None:  # 无 .bili-opus-view，交给其它选择器判定
            return True

        if is_article:
            if not first_class:  # view 已出现但子节点未渲染，等待任意模块后重试
                try:
                    await page.wait_for_selector(
                        OPUS_ARTICLE_ANY_MODULE_SELECTOR,
                        state="visible",
                        timeout=3000,
                    )
                except Exception:
                    pass
                first_class = await page.evaluate(_OPUS_VIEW_FIRST_CHILD_CLASS_JS) or ""
            if not first_class:
                logger.warning(
                    "专栏 opus 页 .bili-opus-view 子节点未渲染，fallback 到 t.bilibili.com"
                )
                return False
            logger.debug(
                "专栏 opus 页就绪（首子={}，跳过 author/title 约束）",
                first_class,
            )
            return True

        if not first_class:  # view 已出现但子节点未渲染，等待后重试一次
            try:
                await page.wait_for_selector(
                    OPUS_READY_FIRST_CHILD_SELECTOR, state="visible", timeout=3000
                )
            except Exception:
                pass
            first_class = await page.evaluate(_OPUS_VIEW_FIRST_CHILD_CLASS_JS) or ""

        ready = _opus_view_first_child_is_ready(first_class)
        if not ready:
            logger.warning(
                "opus 页 .bili-opus-view 首子非 .opus-module-author（{}），"
                "fallback 到 t.bilibili.com",
                first_class or "未渲染",
            )
        return ready

    async def _navigate_dynamic_page(
        self, page: Page, dynamic_id: int, *, is_article: bool = False
    ) -> Tuple[ElementHandle, str]:
        # opus 详情优先；旧版动态页 fallback 到 t.bilibili.com（截图区域见 DYNAMIC_CARD_SELECTORS）
        urls = [
            f"https://www.bilibili.com/opus/{dynamic_id}",
            f"https://t.bilibili.com/{dynamic_id}",
        ]
        last_error: Optional[Exception] = None
        not_found_urls: List[str] = []  # 收到确定性「不存在」信号的候选 URL
        transient_failures: List[str] = []  # 页面已打开但内容未就绪等可重试原因

        for url in urls:
            try:
                logger.debug("正在加载页面: {}", url)
                response = await page.goto(
                    url, wait_until="domcontentloaded", timeout=20000
                )
                if not response or response.status == 404:
                    not_found_urls.append(url)
                    logger.debug("页面返回 404: {}", url)
                    continue

                current_url = page.url
                if _is_dynamic_not_found_url(current_url):
                    not_found_urls.append(url)
                    logger.debug("动态不存在（页面跳转到 {}）", current_url)
                    continue

                await page.wait_for_load_state(state="domcontentloaded", timeout=10000)
                if not await self._wait_for_dynamic_content(page):
                    transient_failures.append(f"{url} 动态内容未渲染")
                    logger.debug("动态内容未在超时内渲染: {}", url)
                    continue
                # 按页面 DOM 校验，不按请求 URL；t.bilibili.com 无 .bili-opus-view 时 _is_opus_page_ready 直接通过
                if not await self._is_opus_page_ready(page, is_article=is_article):
                    transient_failures.append(f"{url} opus 页面未就绪")
                    continue
                card = await self._find_dynamic_card(page)
                if card and not await self._is_login_interstitial(page):
                    logger.info("动态 {} 页面已加载: {}", dynamic_id, current_url)
                    # 尽力而为：B 站页面常有持续请求，networkidle 多数会超时；
                    # 图片加载由 _LOAD_LAZY_IMAGES_JS 单独等待，这里不必久等。
                    try:
                        await page.wait_for_load_state(
                            "networkidle", timeout=_NETWORK_IDLE_TIMEOUT_MS
                        )
                    except Exception as e:
                        logger.debug("等待网络空闲超时，继续截图: {}", e)
                    await page.wait_for_timeout(500)
                    return card, page.url

                if await self._is_login_interstitial(page):
                    transient_failures.append(f"{url} 命中登录墙")
                    logger.debug("页面需要登录，尝试下一个 URL: {}", current_url)
                else:
                    transient_failures.append(f"{url} 未找到动态卡片")
                    logger.debug("页面已加载但未找到动态卡片: {}", current_url)
            except Notfound:
                raise
            except Exception as e:
                last_error = e
                logger.debug("加载页面失败 {}: {}", url, e)

        # 仅当每个候选 URL 都给出确定性「不存在」信号（404 或跳 /0、/404）才判定动态不存在；
        # fallback 超时 / 渲染失败 / 登录墙等 inconclusive 结果优先，不能因首个 URL 404 就误报。
        if transient_failures:
            raise ScreenshotLoadError(
                "动态页面加载失败: " + "; ".join(transient_failures)
            )
        if last_error is not None:
            raise last_error
        if len(not_found_urls) == len(urls):
            raise Notfound("动态不存在")
        raise ScreenshotLoadError("动态页面加载失败: 未知原因")

    async def _prepare_dynamic_card(self, page: Page, card) -> None:
        """展开长文本并解除高度限制，尽量让卡片完整渲染。"""
        await card.evaluate(_PREPARE_DYNAMIC_CARD_JS)
        await page.wait_for_timeout(300)
        await card.evaluate(_PREPARE_DYNAMIC_CARD_JS)
        await page.evaluate(_LOAD_LAZY_IMAGES_JS, card)
        await page.wait_for_timeout(300)
        await card.evaluate(_PREPARE_DYNAMIC_CARD_JS)

    async def _fit_viewport_for_element(self, page: Page, card) -> None:
        """将视口扩大到能容纳整张卡片，避免元素超出默认视口高度。"""
        box = await card.evaluate(_MEASURE_ELEMENT_JS)
        width = max(800, int(box["width"]) + 40)
        height = min(
            MAX_DYNAMIC_SCREENSHOT_HEIGHT,
            max(1080, int(box["y"]) + int(box["height"]) + 80),
        )
        await page.set_viewport_size({"width": width, "height": height})
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(200)

    async def _capture_dynamic_card(self, page: Page, card, dynamic_id: int) -> bytes:
        await self._prepare_dynamic_card(page, card)
        await self._fit_viewport_for_element(page, card)
        await self._prepare_dynamic_card(page, card)

        box = await card.evaluate(_MEASURE_ELEMENT_JS)
        logger.debug(
            "动态 {} 内容区域大小: {}x{}", dynamic_id, box["width"], box["height"]
        )

        if box["height"] > MAX_DYNAMIC_SCREENSHOT_HEIGHT:
            logger.warning(
                "动态 {} 内容过高 ({}px)，截图高度限制为 {}px",
                dynamic_id,
                box["height"],
                MAX_DYNAMIC_SCREENSHOT_HEIGHT,
            )

        for scale in ("device", "css"):
            screenshot = await card.screenshot(type="png", scale=scale)
            if not screenshot:
                raise ScreenshotLoadError("截图结果为空")
            if not await asyncio.to_thread(_is_tiled_screenshot, screenshot):
                return screenshot
            if scale == "device":
                logger.warning(
                    "动态 {} 截图出现重复平铺，改用 1 倍分辨率重截", dynamic_id
                )
        raise ScreenshotLoadError("重截后仍出现重复平铺")

    async def get_dynamic_screenshot_pc(
        self, dynamic_id: int, page: Page, *, is_article: bool = False
    ):
        """加载动态/opus 页面并定位截图区域。"""
        logger.info("开始截图动态 {}{}", dynamic_id, "（专栏）" if is_article else "")

        # 异常由 get_dynamic_screenshot 统一记录一次，避免同一次失败重复打堆栈。
        await page.set_viewport_size({"width": 1920, "height": 1080})
        page.set_default_timeout(30000)

        card, page_url = await self._navigate_dynamic_page(
            page, dynamic_id, is_article=is_article
        )
        return page, card, page_url

    async def get_dynamic_screenshot(
        self,
        dynamic_id: int,
        timeout: int = 30000,
        *,
        is_article: bool = False,
    ) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
        """
        获取动态截图

        Args:
            dynamic_id: 动态ID
            timeout: 超时时间（毫秒）
            is_article: 是否为专栏（DYNAMIC_TYPE_ARTICLE）；专栏不强制 opus 首子约束

        Returns:
            Tuple[图片bytes, 错误信息, 实际截图页面 URL]
        """
        if not self.browser_context:
            return None, "浏览器未初始化", None

        page = None
        try:
            page = await self.browser_context.new_page()
            await Stealth().apply_stealth_async(page)
            page.set_default_timeout(timeout)

            # 首先尝试完整版截图
            try:
                page, card, page_url = await self.get_dynamic_screenshot_pc(
                    dynamic_id, page, is_article=is_article
                )
                screenshot = await self._capture_dynamic_card(page, card, dynamic_id)
                screenshot_size = len(screenshot)
                logger.info(
                    "动态 {} 截图成功，大小: {} bytes", dynamic_id, screenshot_size
                )

                return screenshot, None, page_url

            except Notfound:
                # 动态确实不存在，交给外层做干净的 WARNING 处理，不当作截图异常
                raise
            except ScreenshotLoadError as load_error:
                # 页面加载/渲染的瞬时失败，无需堆栈；调用方会再记录一条 warning。
                logger.debug("动态 {} 页面加载失败: {}", dynamic_id, load_error)
                return None, f"截图失败: {load_error}", None
            except Exception as full_screenshot_error:
                logger.opt(exception=True).error("动态{}截图失败", dynamic_id)
                return None, f"截图失败: {str(full_screenshot_error)}", None

        except Notfound:
            logger.warning("动态 {} 不存在", dynamic_id)
            return None, "动态不存在", None
        except Exception as e:
            error_msg = f"截图失败: {str(e)}"
            logger.opt(exception=True).warning("动态{}截图失败", dynamic_id)
            return None, error_msg, None

        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    logger.opt(exception=True).warning("关闭页面时出错")


# 全局截图器实例
dynamic_screenshot = DynamicScreenshot()

# 浏览器是全局单例，共享同一个 browser_context。所有调用方（动态监控 + 链接解析）
# 都经由本便捷函数，故在此处统一给「同时打开的截图页数」封顶，避免用户刷 opus 链接
# 触发无上限的并发 new_page() 拖垮进程。
_SCREENSHOT_CONCURRENCY = 2
_screenshot_semaphore = asyncio.Semaphore(_SCREENSHOT_CONCURRENCY)
# 串行化占满全部名额的操作，避免两个操作各占一部分名额互相等待。
_close_lock = asyncio.Lock()


async def get_dynamic_screenshot(
    dynamic_id: int,
    *,
    is_article: bool = False,
) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
    """
    获取动态截图的便捷函数

    Args:
        dynamic_id: 动态ID
        is_article: 是否为专栏（DYNAMIC_TYPE_ARTICLE）；专栏不强制 opus 首子约束

    Returns:
        Tuple[图片bytes, 错误信息, 实际截图页面 URL]
    """
    logger.debug("请求获取动态 {} 截图{}", dynamic_id, "（专栏）" if is_article else "")

    while True:
        async with _screenshot_semaphore:
            if dynamic_screenshot.browser_ready:
                result = await dynamic_screenshot.get_dynamic_screenshot(
                    dynamic_id, is_article=is_article
                )
                break
        # 先归还当前名额再等待在途截图结束。排队或启动浏览器期间首账号仍可能改变。
        async with _all_screenshot_slots():
            if dynamic_screenshot.browser_ready:
                continue
            logger.info("为动态 {} 初始化浏览器", dynamic_id)
            success = await dynamic_screenshot.init_browser()
            if not success or not dynamic_screenshot.browser_alive:
                logger.error("浏览器初始化失败")
                return None, "浏览器初始化失败", None
    if error := result[1]:
        logger.warning("动态 {} 截图失败: {}", dynamic_id, error)
    else:
        logger.debug("动态 {} 截图请求完成", dynamic_id)
    return result


@asynccontextmanager
async def _all_screenshot_slots():
    """等进行中的截图完成，独占浏览器，期间新截图排队。"""
    async with _close_lock:
        acquired = 0
        try:
            for _ in range(_SCREENSHOT_CONCURRENCY):
                await _screenshot_semaphore.acquire()
                acquired += 1
            yield
        finally:
            for _ in range(acquired):
                _screenshot_semaphore.release()


async def init_screenshot_service() -> bool:
    """（重新）初始化截图服务；浏览器由动态监控与链接解析共用，先等进行中的截图完成。"""
    async with _all_screenshot_slots():
        return await dynamic_screenshot.init_browser()


async def close_screenshot_service():
    """关闭截图服务；同 init_screenshot_service，先等进行中的截图完成。"""
    async with _all_screenshot_slots():
        await dynamic_screenshot.close_browser()
