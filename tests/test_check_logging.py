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
        "from loguru import logger as own\nown.info('hello')",
        "logger.error(traceback.format_exc())",
        "logger.configure(extra={})",
        "logger.add('log.file')",
        "logger.level('INFO', no=30)",
        "logger.bind(nonebot_log_level=1).info('hi')",
        "from shared.logging.levels import set_file_log_level as set_level\nset_level('TRACE')",
    ],
)
def test_bypass_or_reconfiguration(source):
    assert check(BUSINESS, source)


@pytest.mark.parametrize(
    "source",
    [
        'logger.debug("{}", config.bilibili_cookie)',
        'logger.opt(exception=True).error(f"{snapshot.official_qq_app_secret!r}")',
        'from nonebot.log import logger as log\nlog.info("{key}", key=api_key)',
        'logger.error("{}".format(body.password))',
        'logger.warning("Bearer " + access_token)',
        'logger.debug("{}", headers["Authorization"])',
        'logger.info("{}", os.getenv("WEB_SECRET_KEY"))',
        'logger.info("{}", message_text[:120])',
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
