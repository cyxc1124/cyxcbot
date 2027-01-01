"""Bilibili login endpoints."""

from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, HTTPException, status
from nonebot.log import logger

from admin.deps import AdminUser, RequireSetup
from admin.schemas.bilibili import (
    BilibiliAccountResponse,
    LogoutResponse,
    QrcodeLoginResponse,
    QrcodePollRequest,
    QrcodeStartResponse,
)
from admin.schemas.connections import BilibiliConnectionStatus
from admin.services.connection_status import (
    bilibili_status_message,
    check_bilibili_cookie,
)
from shared.bilibili.accounts import BilibiliAccount, BilibiliAccountsUnreadable
from shared.bilibili.qrcode_login import (
    BilibiliQrcodeError,
    BilibiliQrcodeExpired,
    cookie_info_to_header,
    get_tv_qrcode,
    poll_tv_qrcode_login,
)
from shared.config.service import get_config_service

router = APIRouter(
    prefix="/bilibili",
    tags=["bilibili"],
    dependencies=[RequireSetup],
)


def _login_failure(stage: str, exc: Exception, status_code: int) -> HTTPException:
    reference = uuid4().hex[:12]
    code = exc.code if isinstance(exc, BilibiliQrcodeError) else None
    logger.warning(
        "B 站扫码失败 阶段={} 类型={} 平台码={} 编号={}",
        stage,
        type(exc).__name__,
        code if code is not None else "未知",
        reference,
    )
    return HTTPException(
        status_code=status_code,
        detail=f"B 站{stage}失败，请重新获取二维码。错误编号 {reference}",
    )


@router.get("/login/qrcode", response_model=QrcodeStartResponse)
async def start_qrcode_login(_: AdminUser):
    _require_readable_accounts()
    try:
        qrcode = await get_tv_qrcode()
    except Exception as exc:
        raise _login_failure("获取二维码", exc, status.HTTP_502_BAD_GATEWAY) from None

    url = qrcode["data"]["url"]
    return QrcodeStartResponse(url=url, qrcode=qrcode)


@router.post("/login/qrcode/poll", response_model=QrcodeLoginResponse)
async def poll_qrcode_login(body: QrcodePollRequest, _: AdminUser):
    _require_readable_accounts()
    try:
        login_data = await poll_tv_qrcode_login(body.qrcode)
        cookie_header = cookie_info_to_header(login_data["cookie_info"])
    except BilibiliQrcodeExpired:
        raise HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT,
            detail="二维码已超时，请重新获取",
        ) from None
    except BilibiliQrcodeError as exc:
        raise _login_failure("轮询登录状态", exc, status.HTTP_400_BAD_REQUEST) from None
    except Exception as exc:
        raise _login_failure("轮询登录状态", exc, status.HTTP_502_BAD_GATEWAY) from None

    conn = await check_bilibili_cookie(cookie_header)

    if not conn.get("logged_in"):
        return QrcodeLoginResponse(
            success=False,
            message=bilibili_status_message(conn) or "登录验证未通过，未保存账号",
        )

    uid = conn.get("uid")
    if not uid or not uid.isdigit():
        raise HTTPException(
            status_code=502, detail="登录响应未包含有效 UID，未保存账号"
        )
    try:
        await get_config_service().upsert_bilibili_account(
            BilibiliAccount(
                uid=uid, cookie=cookie_header, username=conn.get("username")
            )
        )
    except BilibiliAccountsUnreadable:
        raise _unreadable_error() from None

    return QrcodeLoginResponse(
        success=True,
        username=conn.get("username"),
        uid=conn.get("uid"),
        message=bilibili_status_message(conn) or "登录成功",
    )


def _unreadable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="已保存的 B 站账号无法解密或读取。请核对原 WEB_SECRET_KEY 并重启，原记录未修改。",
    )


def _require_readable_accounts() -> None:
    if get_config_service().get_snapshot().bilibili_accounts_unreadable:
        raise _unreadable_error()


@router.post("/logout", response_model=LogoutResponse)
async def logout_bilibili(_: AdminUser):
    try:
        await get_config_service().remove_bilibili_account()
    except BilibiliAccountsUnreadable:
        raise _unreadable_error() from None
    return LogoutResponse(success=True, message="已移除全部 B 站账号")


@router.get("/accounts", response_model=list[BilibiliAccountResponse])
async def list_bilibili_accounts(_: AdminUser):
    return [
        BilibiliAccountResponse(uid=row.uid, username=row.username)
        for row in get_config_service().get_snapshot().bilibili_accounts
    ]


@router.post("/accounts/{uid}/test", response_model=BilibiliConnectionStatus)
async def test_bilibili_account(uid: str, _: AdminUser):
    _require_readable_accounts()
    account = next(
        (
            row
            for row in get_config_service().get_snapshot().bilibili_accounts
            if row.uid == uid
        ),
        None,
    )
    if account is None:
        raise HTTPException(status_code=404, detail="B 站账号不存在")
    return await check_bilibili_cookie(account.cookie)


@router.delete("/accounts/{uid}", response_model=LogoutResponse)
async def remove_bilibili_account(uid: str, _: AdminUser):
    try:
        await get_config_service().remove_bilibili_account(uid)
    except BilibiliAccountsUnreadable:
        raise _unreadable_error() from None
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="B 站账号不存在") from exc
    return LogoutResponse(success=True, message="已移除 B 站账号")
