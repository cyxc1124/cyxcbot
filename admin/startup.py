"""Register NoneBot startup hooks for Web Admin and shared services."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext

import uvicorn
from nonebot import get_driver
from nonebot.log import logger

from admin.config import is_web_admin_enabled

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
    from shared.push.channel_state import RuntimePhase

    try:
        channel_svc = get_channel_availability_service()
        if channel_svc.phase is not RuntimePhase.INITIALIZING:
            return
        svc = get_config_service()
        svc.register_reload_callback(reload_log_levels)
        install_channel_lifecycle_hooks(driver, service=channel_svc)
        dispatcher = get_push_dispatcher()
        channel_svc.register_disconnect_callback(dispatcher.on_channel_disconnected)
        _register_push_shutdown_hook(driver, channel_svc, dispatcher)
        store = get_push_queue_store()
        channels_reset = False
        runtime_ready = False
        retry_config = False
        adapter_ready = False

        # The adapter normally opens its socket from on_ready. A deferred load
        # that finishes after this hook must instead connect the runtime itself.
        async def mark_adapter_ready():
            nonlocal adapter_ready
            if not channel_svc.stopping:
                adapter_ready = True

        lifespan = getattr(driver, "_lifespan", None)
        if lifespan is not None:
            lifespan.on_ready(mark_adapter_ready)

        async def recover_queue():
            nonlocal channels_reset, runtime_ready, retry_config
            if not runtime_ready:
                if retry_config:
                    # Monitors may have started with an empty snapshot while
                    # SQLite was busy. Publish the recovered configuration.
                    snapshot = await svc.reload()
                else:
                    retry_config = True
                    snapshot = await svc.load()
                    await reload_log_levels(snapshot)
                if channel_svc.stopping:
                    return
                await apply_official_runtime(snapshot, start_websocket=adapter_ready)
                if channel_svc.stopping:
                    return
                svc.register_reload_callback(on_config_reload)
                runtime_ready = True
            if not channels_reset:
                await channel_svc.record_process_startup()
                channels_reset = True
            if channel_svc.stopping:
                return
            await store.recover_interrupted_items()
            if channel_svc.stopping:
                return
            _register_push_cleanup_job(store)
            try:
                await store.cleanup_terminal_items()
            except Exception as exc:
                logger.warning("启动清理推送队列失败: {}", type(exc).__name__)

        if not await channel_svc.initialize_queue(
            recover_queue,
            on_ready=dispatcher.start,
            on_stopping=lambda: svc.stop_reloads(),
        ):
            logger.warning("配置或推送队列未就绪，等待恢复后再开放投递")
            return
        logger.info("共享服务初始化完成")
    except Exception as exc:
        logger.warning("共享服务初始化失败: {}", exc)


def _register_push_cleanup_job(store) -> None:
    """Register periodic cleanup of aged terminal push items and orphan media."""
    try:
        from nonebot_plugin_apscheduler import scheduler
    except Exception as exc:
        logger.warning(
            "导入 APScheduler 失败，未注册推送队列定时清理任务: {}", type(exc).__name__
        )
        return

    from shared.push import get_channel_availability_service

    channels = get_channel_availability_service()

    async def _cleanup_push_queue_job() -> None:
        if not channels.ready:
            return
        try:
            deleted, pruned = await store.cleanup_terminal_items()
            if deleted or pruned:
                logger.info(
                    "定时清理推送队列终态记录 {} 条、无引用媒体 {} 个",
                    deleted,
                    pruned,
                )
        except Exception as exc:
            logger.warning("定时清理推送队列终态记录失败: {}", type(exc).__name__)

    try:
        scheduler.add_job(
            _cleanup_push_queue_job,
            "interval",
            hours=24,
            id="push_queue_terminal_cleanup",
            replace_existing=True,
        )
    except Exception as exc:
        logger.warning("注册推送队列定时清理任务失败: {}", type(exc).__name__)


def _register_push_shutdown_hook(target_driver, channels, dispatcher) -> None:
    """Abort/drain active push release batches before channel & plugin teardown."""
    global _push_shutdown_registered
    if _push_shutdown_registered:
        return
    _push_shutdown_registered = True

    @target_driver.on_shutdown
    async def _shutdown_push_dispatcher() -> None:
        channels.begin_shutdown()
        try:
            from nonebot_plugin_apscheduler import scheduler

            if scheduler.get_job("push_queue_terminal_cleanup") is not None:
                scheduler.remove_job("push_queue_terminal_cleanup")
        except Exception:
            pass
        try:
            await dispatcher.shutdown(timeout=5.0)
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


class _WebAdminServer(uvicorn.Server):
    def capture_signals(self):
        # 进程信号由外层 NoneBot 驱动处理，面板通过 on_shutdown 退出。
        return nullcontext()

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            host = self.config.host
            port = self.config.port or self.servers[0].sockets[0].getsockname()[1]
            logger.info(
                "Web Admin API 已启动: http://{}:{}",
                f"[{host}]" if ":" in host else host,
                port,
            )


_web_admin: tuple[_WebAdminServer, asyncio.Task[None]] | None = None


async def _serve_web_admin(server: _WebAdminServer) -> None:
    global _web_admin
    try:
        if server.should_exit:
            return
        await server.serve()
        if not server.started:
            logger.error("Web Admin 启动失败，服务在监听前退出")
        elif not server.should_exit:
            logger.error("Web Admin 服务意外退出")
    except (SystemExit, Exception) as exc:
        # Uvicorn 在端口绑定失败时调用 sys.exit，必须在当前任务内接收。
        phase = "运行" if server.started else "启动"
        logger.error(
            "Web Admin {}失败: {}:{} ({})",
            phase,
            server.config.host,
            server.config.port,
            type(exc).__name__,
        )
    finally:
        # Uvicorn 的主循环异常退出时会跳过自带的 shutdown。
        try:
            if any(
                listener.is_serving() for listener in getattr(server, "servers", ())
            ):
                await server.shutdown()
        except Exception as exc:
            logger.warning("关闭 Web Admin 服务失败: {}", type(exc).__name__)
        finally:
            _web_admin = None


async def stop_web_admin_server() -> None:
    if _web_admin is None:
        return
    server, task = _web_admin
    server.should_exit = True
    await task


@driver.on_startup
async def start_web_admin_server():
    """Launch FastAPI on WEB_PORT alongside NoneBot."""
    global _web_admin
    if _web_admin is not None:
        return
    if not is_web_admin_enabled():
        logger.info("已通过 WEB_ADMIN_ENABLED 禁用 Web Admin")
        return

    try:
        from admin.app import create_app
        from admin.config import get_jwt_algorithm, get_web_host, get_web_port
        from shared.logging.broadcast import bridge_uvicorn_loggers
        from shared.logging.sources import UVICORN_LOG_LEVEL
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
            log_level=UVICORN_LOG_LEVEL,
            log_config=None,
            access_log=False,
            loop="asyncio",
            timeout_graceful_shutdown=5,
        )
        bridge_uvicorn_loggers()
        server = _WebAdminServer(config)
        # NoneBot 倒序关停。推送钩子在共享服务启动时注册，面板须后注册，
        # 让在途请求先完成配置重载，再关闭重载入口和推送服务。
        driver.on_shutdown(stop_web_admin_server)
        task = asyncio.create_task(_serve_web_admin(server), name="web-admin")
        _web_admin = (server, task)
    except ValueError as exc:
        logger.warning("Web Admin 未启动: {}", exc)
    except Exception as exc:
        logger.error("Web Admin 启动失败: {}", exc)
