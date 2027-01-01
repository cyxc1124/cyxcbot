"""推送清理和间隔回退日志只记录异常类型，不输出异常参数。"""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from admin import startup  # noqa: E402
from shared import push  # noqa: E402
from shared.config import service  # noqa: E402
from shared.push import dispatcher  # noqa: E402


@pytest.fixture
def logs():
    records = []
    sink = dispatcher.logger.add(
        lambda line: records.append(line.record),
        filter=lambda record: (
            record["function"]
            in {
                "_register_push_cleanup_job",
                "_cleanup_push_queue_job",
                "_resolve_interval",
            }
        ),
        diagnose=False,
    )
    try:
        yield records
    finally:
        dispatcher.logger.remove(sink)
    assert all(record["exception"] is None for record in records)
    assert all("private-" not in record["message"] for record in records)


def test_scheduler_import_failure_warns(monkeypatch, logs):
    monkeypatch.setitem(sys.modules, "nonebot_plugin_apscheduler", None)
    startup._register_push_cleanup_job(Mock())
    assert [record["level"].name for record in logs] == ["WARNING"]
    assert "导入 APScheduler 失败" in logs[0]["message"]
    assert "ModuleNotFoundError" in logs[0]["message"]


@pytest.mark.parametrize("registration_fails", [True, False])
async def test_push_cleanup_failures_warn(monkeypatch, logs, registration_fails):
    scheduler = Mock()
    monkeypatch.setitem(
        sys.modules, "nonebot_plugin_apscheduler", SimpleNamespace(scheduler=scheduler)
    )
    monkeypatch.setattr(
        push, "get_channel_availability_service", lambda: SimpleNamespace(ready=True)
    )
    store = AsyncMock()
    if registration_fails:
        scheduler.add_job.side_effect = RuntimeError("private-scheduler-details")
    else:
        store.cleanup_terminal_items.side_effect = RuntimeError("private-query-details")
    startup._register_push_cleanup_job(store)
    scheduler.add_job.assert_called_once()
    if not registration_fails:
        assert not logs
        await scheduler.add_job.call_args.args[0]()
    assert [record["level"].name for record in logs] == ["WARNING"]
    assert "RuntimeError" in logs[0]["message"]
    assert ("注册" in logs[0]["message"]) == registration_fails


def test_interval_fallback_warns_once_per_minute_and_reports_recovery(
    monkeypatch, logs
):
    owner = dispatcher.PushDispatcher()
    config = Mock()
    config.get_snapshot.side_effect = RuntimeError("private-configuration-details")
    monkeypatch.setattr(service, "get_config_service", lambda: config)
    now = 0
    monkeypatch.setattr(dispatcher, "monotonic", lambda: now)
    for now in (0, 1, 59, 60):
        assert owner._resolve_interval(None) == 15
    assert [record["level"].name for record in logs] == ["WARNING", "WARNING"]
    assert "RuntimeError" in logs[0]["message"]
    assert "15 秒" in logs[0]["message"]

    # 显式参数不读快照，不能误报恢复或触发默认值回退。
    assert owner._resolve_interval(8) == 8
    with pytest.raises(ValueError):
        owner._resolve_interval(0)
    assert config.get_snapshot.call_count == 4
    assert len(logs) == 2

    config.get_snapshot.side_effect = None
    config.get_snapshot.return_value.push_target_interval_seconds = 30
    assert owner._resolve_interval(None) == 30
    assert owner._resolve_interval(None) == 30
    assert len(logs) == 3
    assert logs[2]["level"].name == "INFO"
    assert "恢复" in logs[2]["message"]
    config.get_snapshot.return_value.push_target_interval_seconds = "private-invalid"
    assert owner._resolve_interval(None) == 15
    assert len(logs) == 4
    assert logs[3]["level"].name == "WARNING"
    assert "ValueError" in logs[3]["message"]
