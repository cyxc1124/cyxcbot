"""Douyin cookie validation (ported from douyin-downloader CookieManager)."""

from __future__ import annotations

from .cookie_utils import parse_cookie_header, sanitize_cookies

REQUIRED_COOKIE_KEYS = frozenset({"ttwid", "odin_tt", "passport_csrf_token", "UIFID"})


def validate_cookies(cookies: dict[str, str]) -> bool:
    """Return True when recommended session cookies are present.

    仅判断完整性。解析插件负责提醒，管理页校验不产生业务日志。
    ``msToken`` 可缺，运行时会自动生成。
    ``UIFID`` 计入完整性：详情接口经 Argus 网关，缺了会 403。
    """
    clean = sanitize_cookies(cookies or {})
    missing = [key for key in sorted(REQUIRED_COOKIE_KEYS) if not clean.get(key)]
    if "UIFID" in missing and clean.get("uifid"):
        missing.remove("UIFID")
    return not missing


def validate_cookie_header(cookie_header: str) -> bool:
    return validate_cookies(parse_cookie_header(cookie_header or ""))


def cookies_from_header(cookie_header: str) -> dict[str, str]:
    return sanitize_cookies(parse_cookie_header(cookie_header or ""))
