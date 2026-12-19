"""Register NoneBot startup hooks for Web Admin and shared services."""

from __future__ import annotations

import asyncio
import os

from nonebot import get_driver
from nonebot.log import logger

driver = get_driver()
_push_shutdown_registered = False


@driver.on_startup
async def init_shared_services():
    """Load config from DB."""
    from shared.adapter import sessions as _official_sessions  # noqa: F401
    from shared.adapter.official_runtime import apply_official_runtime, on_config_reload
    from shared.config.service import get_config_service
    from shared.logging.levels import on_config_reload as reload_log_levels
    from shared.push import (
        get_channel_availability_service,
        get_push_dispatcher,
        get_push_queue_store,
        install_channel_lifecycle_hooks,
    )

    try:
        svc = get_config_service()
        svc.register_reload_callback(reload_log_levels)
        install_channel_lifecycle_hooks(driver)
        channel_svc = get_channel_availability_service()
        dispatcher = get_push_dispatcher()
        channel_svc.register_disconnect_callback(dispatcher.on_channel_disconnected)
        snapshot = await svc.load()
        await reload_log_levels(snapshot)
        svc.register_reload_callback(on_config_reload)
        # 首连由 QQ 适配器的 on_ready 启动，避免同一 AppID 建立两个连接。
        await apply_official_runtime(snapshot, start_websocket=False)
        try:
            store = get_push_queue_store()
            await channel_svc.record_process_startup()
            await store.recover_interrupted_items()
            await store.cleanup_terminal_items()
            _register_push_cleanup_job(store)
        except Exception as exc:
            logger.warning("推送队列启动恢复失败: {}", exc)
        _register_push_shutdown_hook(driver)
        logger.info("共享服务初始化完成")
    except Exception as exc:
        logger.warning("共享服务初始化失败: {}", exc)


def _register_push_cleanup_job(store) -> None:
    """Register periodic cleanup of aged terminal push items and orphan media."""
    try:
        from nonebot_plugin_apscheduler import scheduler
    except Exception:
        return

    async def _cleanup_push_queue_job() -> None:
        try:
            deleted, pruned = await store.cleanup_terminal_items()
            if deleted or pruned:
                logger.info(
                    "定时清理推送队列终态记录 {} 条、无引用媒体 {} 个",
                    deleted,
                    pruned,
                )
        except Exception:
            logger.opt(exception=True).warning("定时清理推送队列终态记录失败")

    try:
        scheduler.add_job(
            _cleanup_push_queue_job,
            "interval",
            hours=24,
            id="push_queue_terminal_cleanup",
            replace_existing=True,
        )
    except Exception:
        logger.debug("注册推送队列定时清理任务失败（忽略）")


def _register_push_shutdown_hook(target_driver) -> None:
    """Abort/drain active push release batches before channel & plugin teardown."""
    global _push_shutdown_registered
    if _push_shutdown_registered:
        return
    _push_shutdown_registered = True

    @target_driver.on_shutdown
    async def _shutdown_push_dispatcher() -> None:
        try:
            from nonebot_plugin_apscheduler import scheduler

            if scheduler.get_job("push_queue_terminal_cleanup") is not None:
                scheduler.remove_job("push_queue_terminal_cleanup")
        except Exception:
            pass
        try:
            from shared.push import get_push_dispatcher

            await get_push_dispatcher().shutdown(timeout=5.0)
        except Exception:
            logger.opt(exception=True).warning("停机前排空推送放行批次失败")


@driver.on_startup
async def start_system_metrics_sampler():
    from shared.monitor.system_metrics import start_system_metrics_sampler

    start_system_metrics_sampler()
    logger.debug("系统指标后台采样已启动")


@driver.on_shutdown
async def stop_system_metrics_sampler():
    from shared.monitor.system_metrics import stop_system_metrics_sampler

    await stop_system_metrics_sampler()


@driver.on_startup
async def start_web_admin_server():
    """Launch FastAPI on WEB_PORT alongside NoneBot."""
    if os.getenv("WEB_ADMIN_ENABLED", "true").lower() in ("0", "false", "no"):
        logger.info("已通过 WEB_ADMIN_ENABLED 禁用 Web Admin")
        return

    try:
        import uvicorn

        from admin.app import create_app
        from admin.config import get_jwt_algorithm, get_web_host, get_web_port
        from shared.logging.broadcast import bridge_uvicorn_loggers
        from shared.security.web_secret import require_web_secret_key

        # Fail closed before binding the port when JWT/Fernet secret is missing
        # or a known insecure placeholder (e.g. compose/env.example defaults).
        require_web_secret_key()
        get_jwt_algorithm()

        app = create_app()
        host = get_web_host()
        port = get_web_port()

        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=os.getenv("LOG_LEVEL", "info").lower(),
            log_config=None,
            access_log=False,
            loop="asyncio",
        )
        bridge_uvicorn_loggers()
        server = uvicorn.Server(config)
        asyncio.create_task(server.serve())

        logger.info("Web Admin API 已启动: http://{}:{}", host, port)
    except ValueError as exc:
        logger.warning("Web Admin 未启动: {}", exc)
    except Exception as exc:
        logger.error("Web Admin 启动失败: {}", exc)
