"""Coordinate account changes with QR results awaiting browser shutdown."""

import asyncio
from dataclasses import dataclass

from admin.schemas.douyin import DouyinQrcodeStartResponse
from shared.config.service import ConfigService
from shared.douyin.qrcode_login import (
    DouyinQrcodeError,
    close_qr_session,
    start_qrcode_login,
)
from shared.security.crypto import encrypt_value


@dataclass
class _Login:
    session_id: str | None = None
    committed: bool = False


_write_lock = asyncio.Lock()
_current: _Login | None = None


async def begin_login() -> DouyinQrcodeStartResponse:
    global _current
    async with _write_lock:
        attempt = _current = _Login()
    data = await start_qrcode_login()
    if _current is not attempt:
        await close_qr_session(data["session_id"])
        raise DouyinQrcodeError("扫码请求已失效，请重新获取二维码")
    attempt.session_id = data["session_id"]
    return DouyinQrcodeStartResponse(**data)


async def cancel_login(session_id: str) -> bool:
    """A cancellation that lost the race to a commit must say so."""
    global _current
    async with _write_lock:
        if _current and _current.session_id == session_id:
            if _current.committed:
                return False
            _current = None
    await close_qr_session(session_id)
    return True


async def commit_login(svc: ConfigService, session_id: str, cookie: str) -> None:
    # poll 在浏览器回收前已从会话表摘除自己。提交权保留到这里再核对。
    async with _write_lock:
        if not _current or _current.session_id != session_id or _current.committed:
            raise DouyinQrcodeError("扫码请求已失效，请使用最新二维码")
        await svc.set_settings({"douyin_cookie_encrypted": encrypt_value(cookie)})
        _current.committed = True
        await svc.reload()


async def replace_cookie(svc: ConfigService, cookie: str = "") -> bool:
    """Revoke outstanding logins even when clearing an already empty account."""
    global _current
    async with _write_lock:
        previous, _current = _current, None
        changed = bool(cookie or await svc.get_setting("douyin_cookie_encrypted"))
        if changed:
            await svc.set_settings(
                {"douyin_cookie_encrypted": encrypt_value(cookie) if cookie else ""}
            )
            await svc.reload()
    if previous and previous.session_id and not previous.committed:
        await close_qr_session(previous.session_id)
    return changed
