"""
动态数据获取和解析模块
负责直接调用B站API获取动态数据
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import List, Optional

import aiohttp
from nonebot.log import logger

from shared.bilibili.accounts import bilibili_account_pool
from shared.monitor.check_cycle import PollFailureCollector

from .dynamic_models import DynamicItem

_USER_NAME_CACHE_TTL_SECONDS = 15 * 60
dynamic_poll_failures = PollFailureCollector("dynamic_poll_failures")


def nickname_log_uid(uid: str) -> str:
    return uid if uid.isascii() and uid.isdigit() else "无效"


def _feed_failure(uid: str, reason: str) -> None:
    dynamic_poll_failures.record(reason)
    logger.debug("获取 UP 主 {} 动态失败: {}", uid, reason)


class DynamicFetcher:
    """B站动态数据获取器"""

    def __init__(self, session: aiohttp.ClientSession, cookie: Optional[str] = None):
        self.session = session
        self.cookie = cookie  # 保存cookie供后续使用
        self._user_name_cache: dict[str, tuple[str, float]] = {}
        # B站API请求头
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
            "Referer": "https://space.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

    def _effective_cookie(self, cookie: Optional[str] = None) -> Optional[str]:
        value = (cookie or self.cookie or "").strip()
        return value or None

    def _request_headers(
        self,
        *,
        cookie: Optional[str] = None,
        referer: Optional[str] = None,
    ) -> dict[str, str]:
        headers = self.headers.copy()
        effective_cookie = bilibili_account_pool.select_cookie(
            self._effective_cookie(cookie)
        )
        if effective_cookie:
            headers["Cookie"] = effective_cookie
        if referer:
            headers["Referer"] = referer
        return headers

    async def fetch_user_dynamics(
        self,
        uid: str,
        cookie: Optional[str] = None,
        *,
        after_id: int | None = None,
        on_page: Callable[[list[DynamicItem]], Awaitable[None]] | None = None,
    ) -> Optional[tuple[List[DynamicItem], Optional[int]]]:
        """Fetch the first page, or all pages back to the monitor's cursor."""
        if not self.session:
            return None

        dynamics: dict[int, DynamicItem] = {}
        pinned_id = None
        offset = ""
        seen_offsets = {offset}
        try:
            while True:
                page = await self._fetch_user_dynamic_page(uid, cookie, offset)
                if page is None:
                    return None
                if not isinstance(page, dict) or not isinstance(
                    page.get("items"), list
                ):
                    return _feed_failure(uid, "动态列表无效")
                has_more = page.get("has_more", False)
                if has_more not in (True, False) or (has_more and not page["items"]):
                    return _feed_failure(uid, "分页数据不完整")

                reached_cursor = False
                parsed_page = []
                for item in page["items"]:
                    if not isinstance(item, dict) or not isinstance(
                        item.get("modules"), dict
                    ):
                        return _feed_failure(uid, "动态条目无效")
                    tag = item["modules"].get("module_tag")
                    if tag is not None and (
                        not isinstance(tag, dict)
                        or not isinstance(tag.get("text"), str)
                    ):
                        return _feed_failure(uid, "动态条目无效")
                    is_pinned = bool(tag and tag["text"] == "置顶")
                    raw_id = item.get("id_str")
                    if (
                        not isinstance(raw_id, (int, str))
                        or not str(raw_id).isascii()
                        or not str(raw_id).isdigit()
                    ):
                        return _feed_failure(uid, "动态条目无效")
                    item_id = int(raw_id)
                    if not 0 < item_id < 2**63:
                        return _feed_failure(uid, "动态条目无效")
                    if after_id is not None and not is_pinned and item_id <= after_id:
                        reached_cursor = True
                    # 只有明确归直播监控处理的条目允许跳过。其余解析失败保留整轮游标。
                    if item.get("type") in (
                        "DYNAMIC_TYPE_LIVE_RCMD",
                        "DYNAMIC_TYPE_LIVE",
                    ):
                        continue
                    dynamic = await self._parse_dynamic_item(item, uid, is_pinned)
                    if dynamic is None:
                        log = (
                            logger.debug
                            if dynamic_poll_failures.record("动态解析失败")
                            else logger.warning
                        )
                        log("UP 主 {} 的动态 {} 解析失败，保留监控进度", uid, item_id)
                        return None
                    if not offset and is_pinned:
                        if pinned_id is not None and pinned_id != item_id:
                            return _feed_failure(uid, "置顶动态编号冲突")
                        pinned_id = item_id
                    # Keep one result per post, but a repeated row can supply
                    # earlier publication evidence for the original recipients.
                    dynamics.setdefault(dynamic.id, dynamic)
                    parsed_page.append(dynamic)

                if on_page is not None:
                    await on_page(parsed_page)
                if after_id is None or reached_cursor:
                    break
                if "has_more" not in page and page.get("offset"):
                    # A continuation without an end marker cannot seal the scan.
                    return _feed_failure(uid, "分页数据不完整")
                if not has_more:
                    break
                offset = page.get("offset")
                if (
                    not isinstance(offset, str)
                    or not offset.strip()
                    or offset in seen_offsets
                ):
                    log = (
                        logger.debug
                        if dynamic_poll_failures.record("翻页游标缺失或重复")
                        else logger.warning
                    )
                    log("B 站动态翻页游标缺失或重复，保留监控进度: {}", uid)
                    return None
                seen_offsets.add(offset)

            ordered = sorted(
                dynamics.values(), key=lambda item: item.timestamp, reverse=True
            )
            return ordered, pinned_id
        except (TimeoutError, aiohttp.ClientError, ValueError, OSError) as exc:
            return _feed_failure(uid, type(exc).__name__)
        except Exception as exc:
            if dynamic_poll_failures.record(type(exc).__name__, exc.__traceback__):
                logger.debug("获取 UP 主 {} 动态异常: {}", uid, type(exc).__name__)
            else:
                logger.error("获取 UP 主 {} 动态异常: {}", uid, type(exc).__name__)
            return None

    async def _fetch_user_dynamic_page(
        self, uid: str, cookie: str | None, offset: str
    ) -> dict | None:
        api_url = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
        params = {
            "offset": offset,
            "host_mid": uid,
            "platform": "web",
            "features": "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote",
            "dm_img_str": self._generate_dm_verify_string(),
            "dm_cover_img_str": self._generate_dm_verify_string(),
            "dm_img_list": self._generate_dm_img_list(),
        }
        request_headers = self._request_headers(
            cookie=cookie, referer=f"https://space.bilibili.com/{uid}/dynamic"
        )
        async with self.session.get(
            api_url, params=params, headers=request_headers, timeout=30
        ) as response:
            if response.status != 200:
                return _feed_failure(uid, f"HTTP {response.status}")
            data = json.loads(await response.text())
        code = data.get("code") if isinstance(data, dict) else None
        if type(code) is not int or code != 0:
            return _feed_failure(
                uid, f"API code={code}" if type(code) is int else "响应无效"
            )
        page = data.get("data")
        if not isinstance(page, dict):
            return _feed_failure(uid, "动态列表无效")
        return page

    async def fetch_dynamic_detail(
        self,
        dynamic_id: str,
        cookie: Optional[str] = None,
        *,
        skip_live_dynamic: bool = True,
    ) -> Optional[DynamicItem]:
        """Fetch a single dynamic by ID and parse images/text."""
        if not self.session:
            return None

        dynamic_id = str(dynamic_id).strip()
        if not dynamic_id.isdigit():
            logger.warning("动态 ID 无效: {!r}", dynamic_id)
            return None

        api_url = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
        params = {
            "id": dynamic_id,
            "timezone_offset": "-480",
            "platform": "web",
            "features": "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote",
        }

        request_headers = self._request_headers(
            cookie=cookie,
            referer=f"https://t.bilibili.com/{dynamic_id}",
        )
        logger.debug(
            "B 站动态详情请求: id={}, Cookie={}",
            dynamic_id,
            "已配置" if request_headers.get("Cookie") else "未配置",
        )

        try:
            async with self.session.get(
                api_url,
                params=params,
                headers=request_headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "获取动态 {} 失败: HTTP {}", dynamic_id, response.status
                    )
                    return None

                data = await response.json()
                code = data.get("code")
                if code != 0:
                    logger.warning(
                        "获取动态 {} 失败: API code={}",
                        dynamic_id,
                        code if type(code) is int else "未知",
                    )
                    return None

                item = (data.get("data") or {}).get("item")
                if not item:
                    logger.warning("动态 {} 不存在或响应为空", dynamic_id)
                    return None

                return await self._parse_dynamic_item(
                    item,
                    uid="0",
                    skip_live_dynamic=skip_live_dynamic,
                    requested_id=dynamic_id,
                )
        except asyncio.TimeoutError:
            logger.warning("获取动态 {} 超时", dynamic_id)
            return None
        except Exception as exc:
            logger.error("获取动态 {} 异常: {}", dynamic_id, type(exc).__name__)
            return None

    @staticmethod
    def _extract_live_room_id_from_major(major: dict | None) -> int | None:
        if not major or not isinstance(major, dict):
            return None
        live = major.get("live")
        if isinstance(live, dict) and live.get("id"):
            try:
                return int(live["id"])
            except TypeError, ValueError:
                pass
        live_rcmd = major.get("live_rcmd")
        if isinstance(live_rcmd, dict) and live_rcmd.get("content"):
            try:
                payload = json.loads(live_rcmd["content"])
                room_id = (payload.get("live_play_info") or {}).get("room_id")
                if room_id is not None:
                    return int(room_id)
            except json.JSONDecodeError, TypeError, ValueError:
                pass
        return None

    @classmethod
    def _parse_live_dynamic_content(
        cls, module_dynamic: dict | None
    ) -> tuple[str, str, List[str], int | None]:
        major = (
            module_dynamic.get("major") if isinstance(module_dynamic, dict) else None
        )
        room_id = cls._extract_live_room_id_from_major(major)
        title = ""
        body_text = ""
        images: List[str] = []
        if not isinstance(major, dict):
            return title, body_text, images, room_id

        live_rcmd = major.get("live_rcmd")
        if isinstance(live_rcmd, dict) and live_rcmd.get("content"):
            try:
                payload = json.loads(live_rcmd["content"])
                info = payload.get("live_play_info") or {}
                title = (info.get("title") or "").strip()
                cover = info.get("cover")
                if cover:
                    images = cls._dedupe_images([cover])
                area = (info.get("area_name") or "").strip()
                watched = (
                    (info.get("watched_show") or {}).get("text_large") or ""
                ).strip()
                body_text = " · ".join(part for part in (area, watched) if part)
            except json.JSONDecodeError:
                pass

        live = major.get("live")
        if isinstance(live, dict):
            if not title:
                title = (live.get("title") or "").strip()
            cover = live.get("cover")
            if cover and not images:
                images = cls._dedupe_images([cover])

        return title, body_text, images, room_id

    async def _parse_dynamic_item(
        self,
        item: dict,
        uid: str,
        is_pinned: bool = False,
        *,
        skip_live_dynamic: bool = True,
        requested_id: str | None = None,
    ) -> Optional[DynamicItem]:
        """解析单个动态项。列表由调用方汇总失败，详情使用请求 ID 定位。"""
        try:
            # 提取基本信息
            dynamic_id = item.get("id_str")
            if not dynamic_id:
                if requested_id is not None:
                    logger.warning("解析动态 {} 失败: 缺少 id_str", requested_id)
                return None

            dynamic_id = int(dynamic_id)

            # 提取作者信息
            modules = item.get("modules", {})
            author_module = modules.get("module_author", {})

            # 优先尝试从author子对象获取（主动态的结构）
            author_info = author_module.get("author", {})
            author_uid = author_info.get("mid")

            # 如果没有，则直接从module_author获取（转发动态的结构）
            if not author_uid:
                author_uid = author_module.get("mid", uid)

            author_name = author_info.get("name") or author_module.get("name")
            if author_name:
                name = author_name
            else:
                name = f"UP主_{author_uid}"  # feed 无名称时占位，推送时再补 API

            author_type = author_info.get("type", "AUTHOR_TYPE_NORMAL")

            # 单条时间字段异常不能让整条动态被跳过，仍需交给管理员决定。
            timestamp = 0
            for value in (author_module.get("pub_ts"), item.get("pub_ts")):
                try:
                    if isinstance(value, str):
                        value = int(value)
                    if type(value) in (int, float) and value > 0:
                        datetime.fromtimestamp(value, tz=timezone.utc)
                        timestamp = value
                        break
                except ValueError, OSError, OverflowError:
                    continue
            timestamp_from_api = timestamp > 0

            # 提取动态类型 - 只需基本类型信息用于描述
            bili_dynamic_type = item.get("type", "DYNAMIC_TYPE_WORD")

            is_live_dynamic = bili_dynamic_type in (
                "DYNAMIC_TYPE_LIVE_RCMD",
                "DYNAMIC_TYPE_LIVE",
            )
            # 动态监控轮询跳过直播动态（由 live_monitor 负责）
            if is_live_dynamic and skip_live_dynamic:
                logger.debug(
                    "跳过直播动态: {}, 类型={}, UID={}",
                    dynamic_id,
                    bili_dynamic_type,
                    author_uid,
                )
                return None

            dynamic_type = self._map_dynamic_type(bili_dynamic_type)

            content = ""
            body_text = ""
            title = ""
            images: List[str] = []
            live_room_id: int | None = None
            module_dynamic = modules.get("module_dynamic", {})

            # 特殊处理转发动态 - 需要解析原始动态信息用于描述
            if bili_dynamic_type == "DYNAMIC_TYPE_FORWARD":
                orig_info = self._extract_forward_orig_info(item)
                if orig_info:
                    # 判断是否转发自己的内容
                    orig_author_uid = orig_info.get("author_uid")
                    if orig_author_uid and str(orig_author_uid) == str(author_uid):
                        # 转发自己的内容
                        content = f"转发了自己的{orig_info['type_desc']}"
                    else:
                        # 转发别人的内容
                        content = (
                            f"转发了【{orig_info['author']}】的{orig_info['type_desc']}"
                        )

                orig = item.get("orig")
                if orig and isinstance(orig, dict):
                    orig_modules = orig.get("modules", {})
                    orig_dynamic = orig_modules.get("module_dynamic", {})
                    body_text, title = self._extract_text_from_module_dynamic(
                        orig_dynamic
                    )
                    images = self._extract_images_from_major(
                        orig_dynamic.get("major")
                        if isinstance(orig_dynamic, dict)
                        else None
                    )
            elif is_live_dynamic:
                title, body_text, images, live_room_id = (
                    self._parse_live_dynamic_content(module_dynamic)
                )
            else:
                body_text, title = self._extract_text_from_module_dynamic(
                    module_dynamic
                )
                images = self._extract_images_from_major(
                    module_dynamic.get("major")
                    if isinstance(module_dynamic, dict)
                    else None
                )

            logger.debug(
                "动态 {}: B站类型={}, 映射类型={}, UID={}, 图片数={}",
                dynamic_id,
                bili_dynamic_type,
                dynamic_type,
                author_uid,
                len(images),
            )

            # 创建DynamicItem对象
            dynamic_item = DynamicItem(
                dynamic_id=dynamic_id,
                uid=int(author_uid),
                name=name,
                timestamp=timestamp,
                dynamic_type=dynamic_type,
                title=title,
                content=content,
                body_text=body_text,
                images=images,
                author_type=author_type,
                is_pinned=is_pinned,
                live_room_id=live_room_id,
                avatar=author_info.get("face") or author_module.get("face", ""),
                forward_text=(
                    self._extract_text_from_module_dynamic(module_dynamic)[0]
                    if bili_dynamic_type == "DYNAMIC_TYPE_FORWARD"
                    else ""
                ),
                stats={
                    key: (modules.get("module_stat", {}).get(key) or {}).get("count", 0)
                    for key in ("like", "comment", "forward")
                },
                timestamp_from_api=timestamp_from_api,
            )

            if live_room_id:
                dynamic_item.url = f"https://live.bilibili.com/{live_room_id}"

            # 对于视频动态，尝试提取视频链接而不是动态链接
            if bili_dynamic_type == "DYNAMIC_TYPE_AV":
                try:
                    dynamic_module = modules.get("module_dynamic", {})
                    major = dynamic_module.get("major", {})

                    # 尝试从archive信息中提取视频链接
                    if major and isinstance(major, dict):
                        archive = major.get("archive")
                        if archive and isinstance(archive, dict):
                            # 优先使用bvid构造链接，如果没有则使用aid
                            bvid = archive.get("bvid")
                            if bvid:
                                dynamic_item.url = (
                                    f"https://www.bilibili.com/video/{bvid}"
                                )
                                logger.debug(
                                    "视频动态 {} 使用BV号视频链接: {}",
                                    dynamic_id,
                                    dynamic_item.url,
                                )
                            else:
                                aid = archive.get("aid")
                                if aid:
                                    dynamic_item.url = (
                                        f"https://www.bilibili.com/video/av{aid}"
                                    )
                                    logger.debug(
                                        "视频动态 {} 使用AV号视频链接: {}",
                                        dynamic_id,
                                        dynamic_item.url,
                                    )
                except Exception as e:
                    logger.debug("提取视频链接失败，使用默认动态链接: {}", e)
                    # 失败时保持默认的动态链接

            return dynamic_item

        except Exception as exc:
            if requested_id is not None:
                logger.warning("解析动态 {} 失败: {}", requested_id, type(exc).__name__)
            return None

    @staticmethod
    def _is_placeholder_user_name(uid: str | int, name: str) -> bool:
        return name == f"UP主_{uid}"

    def _get_cached_user_name(self, uid: str) -> Optional[str]:
        entry = self._user_name_cache.get(uid)
        if entry and time.time() - entry[1] < _USER_NAME_CACHE_TTL_SECONDS:
            return entry[0]
        return None

    def _cache_user_name(self, uid: str, name: str) -> None:
        self._user_name_cache[uid] = (name, time.time())

    async def resolve_user_name(
        self, uid: str, feed_name: Optional[str] = None
    ) -> Optional[str]:
        """优先 feed 作者名，其次 TTL 缓存，最后用户信息 API。"""
        uid = str(uid)
        if feed_name and not self._is_placeholder_user_name(uid, feed_name):
            self._cache_user_name(uid, feed_name)
            return feed_name
        cached = self._get_cached_user_name(uid)
        if cached:
            return cached
        return await self._get_user_name_from_api(uid)

    async def _get_user_name_from_api(self, uid: str) -> Optional[str]:
        """从B站API获取用户信息"""
        uid = str(uid)
        cached = self._get_cached_user_name(uid)
        if cached:
            return cached

        from . import wbi

        try:
            user_info_url = "https://api.bilibili.com/x/space/wbi/acc/info"

            # 参数
            params = {
                "mid": uid,
                "token": "",
                "platform": "web",
                "web_location": "1550101",
            }

            # 使用公共 WBI 模块签名
            cookie = bilibili_account_pool.select_cookie(self.cookie)
            signed_query = await wbi.sign_params(self.session, params, cookie)

            if signed_query:
                url = f"{user_info_url}?{signed_query}"
            else:
                # 降级：不使用签名
                url = user_info_url
                logger.debug("无法获取WBI签名，尝试无签名请求")

            # 请求头
            user_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36",
                "Referer": f"https://space.bilibili.com/{uid}/",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }

            if cookie:
                user_headers["Cookie"] = cookie

            if signed_query:
                async with self.session.get(
                    url, headers=user_headers, timeout=10
                ) as response:
                    return await self._parse_user_info_response(response, uid)
            else:
                async with self.session.get(
                    url, params=params, headers=user_headers, timeout=10
                ) as response:
                    return await self._parse_user_info_response(response, uid)

        except Exception as exc:
            logger.debug(
                "查询 UP 主 {} 昵称异常: {}", nickname_log_uid(uid), type(exc).__name__
            )
            return None

    async def _parse_user_info_response(self, response, uid: str) -> Optional[str]:
        """解析用户信息响应"""
        log_uid = nickname_log_uid(uid)
        if response.status != 200:
            logger.debug("查询 UP 主 {} 昵称失败: HTTP {}", log_uid, response.status)
            return None

        data = await response.json()
        code = data.get("code") if isinstance(data, dict) else None
        if type(code) is not int or code != 0:
            logger.debug(
                "查询 UP 主 {} 昵称失败: API code={}",
                log_uid,
                code if type(code) is int else "未知",
            )
            return None

        user_data = data.get("data")
        name = user_data.get("name") if isinstance(user_data, dict) else None
        if not isinstance(name, str) or not name:
            logger.debug("查询 UP 主 {} 昵称失败: 响应缺少昵称", log_uid)
            return None

        self._cache_user_name(uid, name)
        logger.debug("查询 UP 主 {} 昵称成功", log_uid)
        return name

    @staticmethod
    def _normalize_image_url(url: str) -> str:
        """规范化图片 URL"""
        if not url:
            return ""
        url = url.split("@")[0]
        if url.startswith("//"):
            return "https:" + url
        return url

    @classmethod
    def _dedupe_images(cls, images: List[str]) -> List[str]:
        """去重并保持顺序"""
        seen = set()
        result = []
        for url in images:
            normalized = cls._normalize_image_url(url)
            if normalized and normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return result

    @classmethod
    def _extract_images_from_major(cls, major: Optional[dict]) -> List[str]:
        """从动态主体中提取图片 URL"""
        if not major or not isinstance(major, dict):
            return []

        images: List[str] = []

        draw = major.get("draw")
        if isinstance(draw, dict):
            for item in draw.get("items") or []:
                if isinstance(item, dict) and item.get("src"):
                    images.append(item["src"])

        opus = major.get("opus")
        if isinstance(opus, dict):
            for pic in opus.get("pics") or []:
                if isinstance(pic, dict) and pic.get("url"):
                    images.append(pic["url"])

        archive = major.get("archive")
        if isinstance(archive, dict) and archive.get("cover"):
            images.append(archive["cover"])

        article = major.get("article")
        if isinstance(article, dict):
            for cover in article.get("covers") or []:
                if cover:
                    images.append(cover)
            if not article.get("covers") and article.get("cover"):
                images.append(article["cover"])

        return cls._dedupe_images(images)

    @staticmethod
    def _extract_text_from_module_dynamic(
        module_dynamic: Optional[dict],
    ) -> tuple[str, str]:
        """从 module_dynamic 中提取正文和标题"""
        if not module_dynamic or not isinstance(module_dynamic, dict):
            return "", ""

        text_parts: List[str] = []
        title = ""

        desc = module_dynamic.get("desc")
        if isinstance(desc, dict):
            desc_text = (desc.get("text") or "").strip()
            if desc_text:
                text_parts.append(desc_text)

        major = module_dynamic.get("major")
        if isinstance(major, dict):
            opus = major.get("opus")
            if isinstance(opus, dict):
                opus_title = (opus.get("title") or "").strip()
                if opus_title:
                    title = opus_title
                summary = opus.get("summary")
                if isinstance(summary, dict):
                    summary_text = (summary.get("text") or "").strip()
                    if summary_text and summary_text not in text_parts:
                        text_parts.append(summary_text)

            archive = major.get("archive")
            if isinstance(archive, dict):
                archive_title = (archive.get("title") or "").strip()
                if archive_title:
                    if not title:
                        title = archive_title
                    if archive_title not in text_parts:
                        text_parts.append(archive_title)
                archive_desc = (archive.get("desc") or "").strip()
                if archive_desc and archive_desc not in text_parts:
                    text_parts.append(archive_desc)

            article = major.get("article")
            if isinstance(article, dict):
                article_title = (article.get("title") or "").strip()
                if article_title:
                    if not title:
                        title = article_title
                    if article_title not in text_parts:
                        text_parts.append(article_title)

        return "\n".join(text_parts), title

    def _extract_forward_orig_info(self, item: dict) -> Optional[dict]:
        """提取转发动态的原始信息"""
        try:
            # 转发动态的orig信息直接在item根级别
            orig = item.get("orig")

            if not orig:
                return None

            # 提取原始动态的作者信息
            # 注意：转发动态的orig中，作者信息可能有两种结构
            orig_modules = orig.get("modules", {})
            orig_author = orig_modules.get("module_author", {})

            # 优先尝试从author子对象获取（主动态的结构）
            orig_author_info = orig_author.get("author", {})
            orig_author_name = orig_author_info.get("name")
            orig_author_uid = orig_author_info.get("mid")

            # 如果没有，则直接从module_author获取（orig中的结构）
            if not orig_author_name:
                orig_author_name = orig_author.get("name", "未知用户")
                orig_author_uid = orig_author.get("mid")

            # 提取原始动态的类型
            orig_type = orig.get("type", "DYNAMIC_TYPE_UNKNOWN")
            orig_type_desc = self._get_forward_type_description(orig_type, orig)

            return {
                "author": orig_author_name,
                "author_uid": orig_author_uid,
                "type_desc": orig_type_desc,
                "orig_type": orig_type,
            }

        except Exception as e:
            logger.debug("解析转发原始信息失败: {}", e)
            return None

    def _get_forward_type_description(
        self, bili_type: str, orig_data: dict = None
    ) -> str:
        """获取转发类型描述"""
        # 基础类型映射
        type_descriptions = {
            "DYNAMIC_TYPE_WORD": "动态",
            "DYNAMIC_TYPE_DRAW": "图文动态",
            "DYNAMIC_TYPE_FORWARD": "动态",
            "DYNAMIC_TYPE_AV": "视频",
            "DYNAMIC_TYPE_ARTICLE": "专栏",
            "DYNAMIC_TYPE_MUSIC": "音频",
            "DYNAMIC_TYPE_LIVE": "直播",
            "DYNAMIC_TYPE_LIVE_RCMD": "直播",
        }

        logger.debug(
            "获取转发类型描述: bili_type={}, has_orig_data={}",
            bili_type,
            orig_data is not None,
        )

        # 如果有原始数据，尝试从major.type获取更精确的类型
        if orig_data and bili_type == "DYNAMIC_TYPE_AV":
            try:
                # 直接检查major.type，简化逻辑
                major_type = (
                    orig_data.get("modules", {})
                    .get("module_dynamic", {})
                    .get("major", {})
                    .get("type")
                )

                logger.debug("转发视频检查: major_type={}", major_type)

                # 检查是否是投稿视频
                if major_type == "MAJOR_TYPE_ARCHIVE":
                    logger.debug("确认是投稿视频，返回'视频'")
                    return "视频"
                elif major_type:
                    logger.debug("其他major_type: {}", major_type)
                else:
                    logger.debug("没有找到major.type")
            except Exception:
                logger.opt(exception=True).debug("解析转发视频类型失败")

        result = type_descriptions.get(bili_type, "动态")
        logger.debug("返回转发类型描述: {}", result)
        return result

    def _generate_dm_img_list(self) -> str:
        """生成dm图像列表，参考RSSHub的getDmImgList实现"""
        import random

        # 生成高斯分布的随机坐标 (参考RSSHub的generateGaussianInteger)
        def generate_gaussian_integer(mean: float, std: float) -> int:
            # 使用Box-Muller变换生成高斯分布随机数
            import math

            u1 = random.random()
            u2 = random.random()
            z0 = math.sqrt(-2 * math.log(u1)) * math.cos(2 * math.pi * u2)
            return max(int(round(z0 * std + mean)), 0)

        # 生成基础坐标
        x = generate_gaussian_integer(1245, 5)
        y = generate_gaussian_integer(1285, 5)

        # 按照RSSHub的算法计算最终坐标
        final_x = 3 * x + 2 * y
        final_y = 4 * x - 5 * y

        # 生成时间戳 (围绕30的随机数)
        timestamp = generate_gaussian_integer(30, 5)

        # 构建dm图像列表 - 与RSSHub完全一致的格式
        dm_img_data = [
            {"x": final_x, "y": final_y, "z": 0, "timestamp": timestamp, "type": 0}
        ]

        return json.dumps(dm_img_data)

    def _generate_dm_verify_string(self) -> str:
        """生成dm验证字符串，参考RSSHub的实现"""
        import base64

        # 模拟RSSHub: Buffer.from('no webgl').toString('base64').slice(0, -2)
        return base64.b64encode(b"no webgl").decode()[:-2]

    def _map_dynamic_type(self, bili_type: str) -> int:
        """将B站动态类型映射为内部类型编号

        B站动态类型映射：
        - DYNAMIC_TYPE_WORD: 纯文字动态
        - DYNAMIC_TYPE_DRAW: 图文动态
        - DYNAMIC_TYPE_FORWARD: 转发动态
        - DYNAMIC_TYPE_AV: 投稿视频动态
        - DYNAMIC_TYPE_ARTICLE: 投稿专栏动态
        - DYNAMIC_TYPE_MUSIC: 投稿音频动态
        """
        type_mapping = {
            "DYNAMIC_TYPE_WORD": 4,  # 文字动态
            "DYNAMIC_TYPE_DRAW": 2,  # 图文动态
            "DYNAMIC_TYPE_FORWARD": 1,  # 转发动态
            "DYNAMIC_TYPE_AV": 8,  # 投稿视频
            "DYNAMIC_TYPE_ARTICLE": 64,  # 投稿专栏
            "DYNAMIC_TYPE_MUSIC": 256,  # 投稿音频
            "DYNAMIC_TYPE_LIVE": 16,  # 直播动态
            "DYNAMIC_TYPE_LIVE_RCMD": 16,  # 直播推荐
        }

        return type_mapping.get(bili_type, 0)  # 默认其他动态
