"""
X (Twitter) 监控插件
监控 X 博主新推文，并向配置的 QQ 群/好友推送通知
"""

from nonebot import get_driver
from nonebot.log import logger

from shared.adapter.bots import is_console_bot

from . import x_monitor

driver = get_driver()


async def _start_monitor() -> None:
    try:
        await x_monitor.start_x_monitor()
    except Exception:
        logger.opt(exception=True).error("X 监控初始化失败")


@driver.on_startup
async def _on_startup():
    """采集与消息通道独立，应用启动后即可暂存离线期间的推文。"""
    await _start_monitor()


@driver.on_bot_connect
async def _on_bot_connect(bot):
    """仅在启动失败时补试。重连不替换仍在工作的采集实例。"""
    if is_console_bot(bot) or x_monitor.x_monitor_instance is not None:
        return
    await _start_monitor()


@driver.on_bot_disconnect
async def _on_bot_disconnect(bot):
    """通道可用性由统一推送服务记录，离线时继续采集。"""
    logger.debug("机器人 {} 断开，X 监控继续轮询", bot.self_id)


@driver.on_shutdown
async def _on_shutdown():
    """应用关闭时确保监控完全停止"""
    logger.info("应用关闭，确保 X 监控完全停止...")
    try:
        await x_monitor.stop_x_monitor()
        logger.info("X 监控已在应用关闭时完全停止")
    except Exception:
        logger.opt(exception=True).error("应用关闭时 X 监控停止失败")


__plugin_meta__ = {
    "name": "X 监控",
    "description": "监控 X (Twitter) 博主新推文并推送到 QQ 群/好友",
    "usage": "在 Web Admin 配置 Bearer Token、代理与监听博主后自动推送（v1 无群命令）",
    "version": "1.0.0",
    "author": "cyxcbot",
}
