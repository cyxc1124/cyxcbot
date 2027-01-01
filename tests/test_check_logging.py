"""Examples and boundaries for the dependency-free logging check."""

from pathlib import Path

import pytest

from scripts.check_logging import check, main

BUSINESS = Path("plugins/example/handler.py")


@pytest.mark.parametrize(
    "source",
    [
        "print('debug')",
        "sys.stderr.write('debug')",
        "import logging as std\nstd.getLogger(__name__)",
        "from logging import warning as warn\nwarn('failed')",
        "logging.root.setLevel(50)",
        "from logging import root as log_root\nlog_root.addHandler(handler)",
        "from loguru import logger as own\nown.info('hello')",
        "logger.error(traceback.format_exc())",
        "from traceback import print_exception as show\nshow(exc)",
        "logger.error(traceback.format_exception(exc))",
        "traceback.print_stack()",
        "logger.configure(extra={})",
        "logger.add('log.file')",
        "logger.level('INFO', no=30)",
        "logger.bind(nonebot_log_level=1).info('hi')",
        "from shared.logging.levels import set_file_log_level as set_level\nset_level('TRACE')",
        "from shared.logging.sources import configure_logging\nconfigure_logging()",
        "from shared.logging.file_sink import install_file_log_sink\ninstall_file_log_sink()",
        "from shared.logging import install_log_broadcast\ninstall_log_broadcast()",
        "from shared.logging.inbound import install_inbound_log_policy\ninstall_inbound_log_policy()",
    ],
)
def test_bypass_or_reconfiguration(source):
    assert check(BUSINESS, source)


@pytest.mark.parametrize(
    "source",
    [
        "from shared.logging.levels import on_config_reload as reload_levels\nawait reload_levels(snapshot)",
        "from shared.logging.broadcast import bridge_uvicorn_loggers\nbridge_uvicorn_loggers()",
    ],
)
def test_admin_startup_hooks_do_not_allow_reconfiguration_in_plugins(source):
    assert check(BUSINESS, source)
    assert not check(Path("admin/startup.py"), source)
    assert check(Path("admin/startup.py"), "logging.root.setLevel(50)")


@pytest.mark.parametrize(
    "source",
    [
        'from shared.adapter.inbound import plaintext_of as body\nlogger.info("{}", body(event))',
        'from .message_text import collect_message_text\nlogger.debug("{}", collect_message_text(event))',
        'logger.debug("{}", config.bilibili_cookie)',
        'logger.opt(exception=True).error(f"{snapshot.official_qq_app_secret!r}")',
        'from nonebot.log import logger as log\nlog.info("{key}", key=api_key)',
        'logger.error("{}".format(body.password))',
        'logger.warning("Bearer " + access_token)',
        'logger.debug("{}", headers["Authorization"])',
        'logger.info("{}", os.getenv("WEB_SECRET_KEY"))',
        'from os import getenv\nlogger.info("{}", getenv("WEB_SECRET_KEY"))',
        "from os import getenv as env\nlogger.info(f\"{env('SQLALCHEMY_DATABASE_URL')}\")",
        'logger.info("{}", event.message)',
        'logger.debug("{}", event.get_message())',
        'logger.info(f"{event.get_plaintext().strip()}")',
        'logger.info("{}", event.reply.message.extract_plain_text())',
        'logger.info("{}", message_text[:120])',
        'logger.info("{}", cookies["SESSDATA"])',
        'logger.info("{}", request.cookies.get(SESSION_COOKIE))',
        'logger.error("{}", token.strip())',
        'logger.info("{}", token or "")',
        'logger.debug("{}", config.bilibili_cookie or "未配置")',
        'logger.debug("{}", enabled and api_key)',
        'logger.warning("{}", os.getenv("WEB_SECRET_KEY") or "-")',
        'logger.warning("{}", headers.get("X-Api-Key"))',
        'logger.info("{}", headers["Set-Cookie"])',
    ],
)
def test_sensitive_arguments_even_in_infrastructure(source):
    for path in (BUSINESS, Path("bot.py"), Path("shared/logging/example.py")):
        assert check(path, source)


def test_normal_diagnostics_and_examples():
    assert not check(
        BUSINESS,
        """
from nonebot.log import logger
logger.info("Cookie 已配置 {}", bool(config.bilibili_cookie))
logger.info("配置状态 {} {} {}", has_cookie, state.is_token, result["has_password"])
logger.info("消息长度 {}", len(event.get_plaintext()))
logger.info("有消息 {}", bool(event.message))
logger.info("状态 {}", result.message)
logger.debug("{}", msg)
logger.info("{}", os.getenv("LOG_LEVEL"))
logger.info("凭据状态 {}", token and "已设置" or "未设置")
logger.info("Token {}", "已配置" if token else "未配置")
logger.info("{}", len(cookies))
logger.debug("{}", mask_database_url(db_url))
logger.opt(exception=True).error("加载失败")
logger.level("INFO")
if __name__ == "__main__":
    print("usage")
""",
    )
    assert not check(Path("shared/logging/levels.py"), "logger.configure(extra={})")
    assert check(Path("bot.py"), "if __name__ == '__main__': print('unexpected')")


def test_syntax_warning_cannot_echo_source_or_disable_checks(tmp_path, capsys, recwarn):
    path = tmp_path / "bot.py"
    path.write_text(r'print("source-marker\q")', encoding="utf-8")
    assert main(tmp_path) == 1
    assert not recwarn.list
    output = capsys.readouterr().err
    assert "source-marker" not in output
    assert "bot.py:1: 请使用 NoneBot 日志及异常处理" in output


def test_scan_only_runtime_files_and_never_echo_source(tmp_path, capsys):
    (tmp_path / "bot.py").write_text("logging.getLogger()", encoding="utf-8")
    for folder in ("tests", "scripts", "utils"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "probe.py").write_text(
            'print("source-marker")', encoding="utf-8"
        )
    assert main(tmp_path) == 1
    output = capsys.readouterr().err
    assert "source-marker" not in output
    assert "utils/probe.py:1" in output.replace("\\", "/")
    (tmp_path / "utils/probe.py").write_text("logger.debug('ok')", encoding="utf-8")
    assert main(tmp_path) == 0
