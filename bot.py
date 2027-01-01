import logging
import os
import pkgutil
import sys
from pathlib import Path

import nonebot
from nonebot.adapters.console import Adapter as ConsoleAdapter  # 避免重复命名
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter  # 添加OneBot适配器
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.log import LoguruHandler, logger

from shared.logging.levels import default_log_levels
from shared.security.database_url import mask_database_url
from shared.security.tls import configure_tls

# 启动时记录仍通过环境变量生效的配置
_SECRET_ENV_VARS = frozenset({"WEB_SECRET_KEY"})
_OBSOLETE_ENV_EXACT = frozenset({"NOTIFY_GROUPS", "BILIBILI_COOKIE", "SUPERUSERS"})
_OBSOLETE_ENV_PREFIXES = (
    "DYNAMIC_MONITOR_",
    "LIVE_MONITOR_",
    "STATUS_CHECK_",
)


def _detect_runtime() -> str:
    if any(key.startswith(("KUBERNETES_", "KUBE_")) for key in os.environ):
        return "Kubernetes"
    if os.getenv("DOCKER_CONTAINER", "").lower() == "true" or os.path.exists(
        "/.dockerenv"
    ):
        return "Docker"
    return "本地"


def _format_env_value(key: str, value: str | None) -> str:
    if value is None or not str(value).strip():
        return "(未设置)"
    if key in _SECRET_ENV_VARS:
        return "(已设置)" if value.strip() else "(未设置)"
    if key == "SQLALCHEMY_DATABASE_URL":
        return mask_database_url(value)
    return value


def _collect_obsolete_env_vars() -> list[str]:
    obsolete: list[str] = []
    for key in os.environ:
        if key in _OBSOLETE_ENV_EXACT:
            obsolete.append(key)
        elif any(key.startswith(prefix) for prefix in _OBSOLETE_ENV_PREFIXES):
            obsolete.append(key)
    return sorted(obsolete)


def log_startup_config() -> None:
    """Log environment variables that still affect runtime; plugin config lives in Web Admin."""
    runtime = _detect_runtime()
    logger.info("运行环境: {}", runtime)

    env_file = Path(".env")
    if runtime == "本地" and env_file.exists():
        logger.info("本地配置文件: {}", env_file.resolve())

    startup_vars = {
        "NoneBot": [
            "HOST",
            "PORT",
            "DRIVER",
            "COMMAND_START",
            "COMMAND_SEP",
        ],
        "日志文件": [
            "LOG_FILE_ENABLED",
            "LOG_FILE_PATH",
            "LOG_FILE_ROTATION",
            "LOG_FILE_RETENTION",
        ],
        "Web Admin": ["WEB_HOST", "WEB_PORT", "WEB_ADMIN_ENABLED", "WEB_SECRET_KEY"],
        "数据库": ["SQLALCHEMY_DATABASE_URL"],
        "构建信息": [
            "GIT_TAG",
            "GIT_BRANCH",
            "GIT_COMMIT",
            "BUILD_TIME",
            "BUILD_NUMBER",
            "BUILD_VERSION",
        ],
    }

    for category, keys in startup_vars.items():
        items = [f"{key}={_format_env_value(key, os.getenv(key))}" for key in keys]
        logger.info("{}: {}", category, " | ".join(items))

    obsolete = _collect_obsolete_env_vars()
    if obsolete:
        logger.warning(
            "检测到已弃用的环境变量（不再生效，请在 Web Admin 中配置）: "
            + ", ".join(obsolete)
        )

    logger.info("业务配置（监控、Cookie、模板、权限等）由 Web Admin / 数据库管理")


def _install_stdlib_log_bridge(*plugin_bridges: type[logging.Handler]) -> None:
    """Bridge stdlib logging into the NoneBot/loguru pipeline."""
    bridge_types = (LoguruHandler, *plugin_bridges)
    root = logging.getLogger()

    def needs_bridge(record: logging.LogRecord) -> bool:
        # APScheduler 和 Uvicorn 会在启动期间增删自己的桥接，按当前传播链判断。
        source = logging.getLogger(record.name)
        while source is not None and source is not root:
            for handler in source.handlers:
                if (
                    isinstance(handler, bridge_types)
                    and record.levelno >= handler.level
                ):
                    return False
            source = source.parent
        return True

    bridge = LoguruHandler()
    bridge.addFilter(needs_bridge)
    root.handlers = [bridge]
    root.setLevel(logging.DEBUG)


def configure_logging() -> None:
    """Tune noisy third-party stdlib loggers.

    LOG_LEVEL is read by NoneBot during nonebot.init() and controls terminal
    output only; this does not change nonebot.log.logger filtering.
    """
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # aiosqlite logs the bound values along with every statement at DEBUG.
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    if log_level == "DEBUG":
        logging.getLogger("aiohttp").setLevel(logging.WARNING)
        logging.getLogger("playwright").setLevel(logging.WARNING)
    else:
        logging.getLogger("aiohttp").setLevel(logging.ERROR)
        logging.getLogger("playwright").setLevel(logging.ERROR)


def _ensure_sqlite_parent_dir(url: str) -> None:
    """为相对路径的 SQLite 数据库自动创建父目录（如 data/）。"""
    if not url.lower().startswith("sqlite") or "///" not in url:
        return
    db_part = url.split("///", 1)[1].split("?", 1)[0]
    if not db_part or db_part == ":memory:":
        return
    db_path = Path(db_part)
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)


def _configure_alembic_auto_upgrade() -> None:
    """启动时自动执行 Alembic upgrade，不弹出人工确认。"""
    import click

    _confirm = click.confirm

    def _auto_confirm(message: str, *args, **kwargs) -> bool:
        if "迁移" in message:
            return True
        return _confirm(message, *args, **kwargs)

    click.confirm = _auto_confirm  # type: ignore[method-assign]


# 尽早加载 .env（供 SQLALCHEMY_DATABASE_URL、WEB_SECRET_KEY 等使用）
_env_path = Path(".env")
if _env_path.exists():
    try:
        from dotenv import load_dotenv

        load_dotenv(_env_path)
    except ImportError:
        pass

configure_tls()

# 默认 SQLite 路径（与 env.example 一致）
if not os.getenv("SQLALCHEMY_DATABASE_URL"):
    os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite+aiosqlite:///data/cyxcbot.db"

# 官方 Bot 凭证在 Web Admin 保存后才热连接，DRIVER 必须启动时带 HTTP+WS 客户端
os.environ.setdefault("DRIVER", "~fastapi+~httpx+~websockets")

_db_url = os.getenv("SQLALCHEMY_DATABASE_URL", "sqlite+aiosqlite:///data/cyxcbot.db")
_ensure_sqlite_parent_dir(_db_url)
_app_base = (
    Path(sys._MEIPASS)
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
_migrations_dir = _app_base / "shared" / "db" / "migrations"

from shared.db.alembic_repair import repair_alembic_version_if_needed
from shared.logging.levels import read_startup_levels


def _prepare_database(url: str):
    levels = default_log_levels()
    logger.configure(extra={"nonebot_log_level": levels[0]})

    def apply_saved_levels(conn):
        nonlocal levels
        levels = read_startup_levels(conn)
        logger.configure(extra={"nonebot_log_level": levels[0]})

    repair_alembic_version_if_needed(url, before_repair=apply_saved_levels)
    return levels


_terminal_level, _file_level = _prepare_database(_db_url)
_configure_alembic_auto_upgrade()

# NoneBot 初始化时会在 DEBUG 打印完整配置。此时只有终端 sink，临时限制到 INFO 及以上。
# 插件可能再次解析 .env。NoneBot 2.5 的配置模块只记录带原值的解析 TRACE。
logger.disable("nonebot.config")
with logger.contextualize(
    nonebot_log_level=max(logging.INFO, logger.level(_terminal_level).no)
):
    # alembic_startup_check=True：通过 Alembic upgrade 应用 migrations/ 中的迁移。
    # 勿用 False（sync）：模型与库不一致且 autogenerate 失败时会回退为删表重建，导致数据丢失。
    nonebot.init(
        log_level=_terminal_level,
        sqlalchemy_database_url=_db_url,
        alembic_startup_check=True,
        alembic_version_locations=_migrations_dir,
    )

nonebot.load_plugin("nonebot_plugin_orm")
from nonebot_plugin_orm.utils import LoguruHandler as ORMLoguruHandler

import admin.startup  # noqa: F401
import shared.db.models  # noqa: F401

_install_stdlib_log_bridge(ORMLoguruHandler)
configure_logging()

from admin.config import is_web_admin_enabled
from shared.logging.broadcast import install_log_broadcast
from shared.logging.file_sink import install_file_log_sink

if is_web_admin_enabled():
    install_log_broadcast()
install_file_log_sink(level=_file_level)
logger.info("终端日志级别: {}", _terminal_level)

# 记录启动配置（在 NoneBot 初始化之后）
log_startup_config()

from shared.logging.inbound import install_inbound_log_policy

install_inbound_log_policy()

# 配置控制台适配器为无头模式
nonebot.get_driver().config.console_headless_mode = True

# 注册适配器
driver = nonebot.get_driver()
driver.register_adapter(ConsoleAdapter)
driver.register_adapter(OneBotAdapter)
driver.register_adapter(QQAdapter)

# 加载插件
try:
    nonebot.load_builtin_plugins("echo")  # 内置插件
    if getattr(sys, "frozen", False):
        # PyInstaller 下插件在 _MEIPASS/plugins；load_plugins(绝对路径) 会被
        # nonebot 相对 CWD 转成 _internal.plugins.*，故按模块名显式加载。
        _plugins_dir = Path(sys._MEIPASS) / "plugins"
        for _module in pkgutil.iter_modules([str(_plugins_dir)]):
            if not _module.name.startswith("_"):
                nonebot.load_plugin(f"plugins.{_module.name}")
    else:
        nonebot.load_plugins("plugins")
    logger.info("插件加载完成")
except Exception:
    logger.opt(exception=True).error("插件加载失败")
    raise

if __name__ == "__main__":
    if driver.type.partition("+")[0] in ("fastapi", "quart"):
        nonebot.run(access_log=False)
    else:
        nonebot.run()
