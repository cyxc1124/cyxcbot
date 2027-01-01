"""Apply Web Admin official QQ credentials to nonebot-adapter-qq at runtime."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from nonebot.adapters import Bot
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq.exception import NetworkError
from nonebot.adapters.qq.models import Dispatch
from nonebot.log import logger

from shared.adapter.bots import is_current_official_bot

if TYPE_CHECKING:
    from shared.config.types import AppConfigSnapshot

_applied_key: tuple[str, str, bool] | None = None


class OfficialQQAdapter(QQAdapter):
    """首个 Webhook 在等待 bot.me() 期间可能发生凭据热更新。"""

    async def _call_api(self, bot: QQBot, api: str, **data: Any) -> Any:
        try:
            return await super()._call_api(bot, api, **data)
        except NetworkError as exc:
            # QQ SDK 会将不完整的鉴权响应拼入异常。调用方可能直接保存异常文本。
            if (exc.msg or "").startswith(
                "Get authorization failed with invalid response"
            ):
                raise NetworkError("官方 QQ 鉴权响应不完整") from None
            raise

    def bot_connect(self, bot: Bot) -> None:
        if is_current_official_bot(bot):
            super().bot_connect(bot)

    def dispatch_event(self, bot: QQBot, payload: Dispatch) -> None:
        # 同一 AppID 已重新上线时，SDK 会跳过 bot_connect 直接派发。
        if is_current_official_bot(bot):
            super().dispatch_event(bot, payload)


def _mask_app_id(app_id: str) -> str:
    text = app_id.strip()
    if len(text) <= 4:
        return text
    return f"...{text[-4:]}"


def _bot_info(app_id: str, secret: str, use_websocket: bool):
    from nonebot.adapters.qq.config import BotInfo, Intents

    intents = Intents(
        guilds=False,
        guild_members=False,
        guild_messages=False,
        guild_message_reactions=False,
        direct_message=False,
        group_members=True,
        c2c_group_at_messages=True,
        message_audit=False,
        at_messages=False,
    )
    return BotInfo.model_validate(
        {
            "id": app_id,
            "secret": secret,
            "intent": intents,
            "use_websocket": use_websocket,
        }
    )


def _get_adapter():
    import nonebot

    return nonebot.get_adapter(OfficialQQAdapter)


async def _disconnect(adapter) -> None:
    # 先撤销旧凭据，再等待任务退出。未完成的 Webhook 不在 adapter.tasks 内。
    adapter.qq_config.qq_bots = []
    # run_bot_websocket 立刻返回，真正的网关长连接在 adapter.tasks（_forward_ws）
    tasks = getattr(adapter, "tasks", None)
    pending: list[asyncio.Task] = []
    if isinstance(tasks, set):
        pending = [task for task in list(tasks) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        tasks.clear()
    for bot in list(adapter.bots.values()):
        try:
            adapter.bot_disconnect(bot)
        except Exception:
            logger.opt(exception=True).warning("断开官方 Bot {} 失败", bot.self_id)


async def apply_official_runtime(
    snapshot: AppConfigSnapshot, *, start_websocket: bool = True
) -> None:
    """Apply official QQ webhook or legacy websocket credentials."""
    global _applied_key

    app_id = (snapshot.official_qq_app_id or "").strip()
    secret = snapshot.official_qq_app_secret or ""
    use_ws = bool(snapshot.official_qq_use_websocket)
    key = (app_id, secret, use_ws)

    try:
        adapter = _get_adapter()
    except Exception:
        logger.debug("官方 QQ 适配器尚未注册，跳过热连接")
        return

    if not app_id or not secret:
        if _applied_key is not None or adapter.qq_config.qq_bots:
            await _disconnect(adapter)
            _applied_key = None
            if not secret and getattr(snapshot, "official_qq_app_secret_set", False):
                logger.warning("官方 Bot 已保存的 AppSecret 无法解密，已断开连接")
            else:
                logger.info("官方 Bot 凭证已清除，已断开连接")
        return

    from shared.adapter.bots import iter_official_bots

    if _applied_key == key:
        # Webhook 在首次有效回调后注册 Bot；同一配置无需重建。
        if not use_ws or iter_official_bots():
            return

    await _disconnect(adapter)
    info = _bot_info(app_id, secret, use_ws)
    adapter.qq_config.qq_bots = [info]
    if use_ws and start_websocket:
        task = asyncio.create_task(adapter.run_bot_websocket(info))
        adapter_tasks = getattr(adapter, "tasks", None)
        if isinstance(adapter_tasks, set):
            task.add_done_callback(adapter_tasks.discard)
            adapter_tasks.add(task)
        logger.info("官方 Bot WebSocket 已安排连接 AppID {}", _mask_app_id(app_id))
    elif use_ws:
        logger.info(
            "官方 Bot WebSocket 已配置 AppID {}，等待适配器启动", _mask_app_id(app_id)
        )
    else:
        logger.info(
            "官方 Bot 使用 Webhook AppID {}，等待开放平台 POST /qq/webhook（NoneBot 端口，不是 Web Admin）。本机没有公网转发时收不到消息",
            _mask_app_id(app_id),
        )
    _applied_key = key


async def on_config_reload(snapshot: AppConfigSnapshot) -> None:
    await apply_official_runtime(snapshot)
