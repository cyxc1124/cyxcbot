"""Disabled subscriptions and optional account diagnostics."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin

from shared.config.command_aliases import CommandAliasEntry
from shared.config.types import AppConfigSnapshot


@pytest.fixture
def notices():
    records = []
    handler = logger.add(
        lambda msg: records.append(msg.record["message"]),
        level="WARNING",
        filter=lambda r: (
            r["file"].name
            in ("__init__.py", "live_monitor.py", "dynamic_monitor.py", "x_monitor.py")
        ),
    )
    try:
        yield records
    finally:
        logger.remove(handler)


@pytest.mark.parametrize("kind", ["live", "dynamic", "x"])
async def test_empty_and_already_started_monitors_are_quiet(kind, monkeypatch, notices):
    plugin = _load_plugin("optional_" + kind, kind + "_monitor")
    mod = getattr(plugin, "live_monitor_mod" if kind == "live" else kind + "_monitor")
    start = getattr(mod, "start_" + kind + "_monitor")
    monkeypatch.setattr(mod, "_ensure_config_reload_registered", MagicMock())
    monkeypatch.setattr(mod.Config, "from_service", lambda: mod.Config())
    for instance in [None, SimpleNamespace(is_running=True)]:
        monkeypatch.setattr(mod, kind + "_monitor_instance", instance)
        await start()
    assert not notices


@pytest.mark.parametrize("kind", ["douyin", "x"])
@pytest.mark.parametrize("scope", ["group", "user"])
async def test_parser_warning_needs_enabled_and_allowed_session(
    kind, scope, monkeypatch, notices
):
    m = _load_plugin("optional_parser_" + kind + scope, kind + "_link_parser")
    snapshot = AppConfigSnapshot(
        message_group_restrict=True, message_private_restrict=True
    )
    cfg = m.Config()
    service = MagicMock()
    service.get_snapshot.return_value = snapshot
    monkeypatch.setattr(m, "get_config_service", lambda: service)
    monkeypatch.setattr(m, "get_config", lambda: cfg)
    if kind == "x":
        monkeypatch.setattr(m, "_missing_bearer_reported", False)
    start = getattr(m, "_" + kind + "_link_parser_startup")
    await start()
    policies = getattr(snapshot, f"{kind}_link_parser_{scope}_policies")
    allowlist = getattr(snapshot, f"message_enabled_{scope}_ids")
    policies["123"] = SimpleNamespace(enabled=True)
    await start()
    allowlist.append("123")
    policies["123"].enabled = False
    await start()
    assert not notices
    policies["123"].enabled = True
    await start()
    assert len(notices) == 1
    if kind == "x":
        assert not m._check_bearer(cfg)
        assert len(notices) == 1
        cfg.x_api_bearer = "sample"
        assert m._check_bearer(cfg)
        cfg.x_api_bearer = ""
        assert not m._check_bearer(cfg)
        assert len(notices) == 2


async def test_video_cookie_hint_requires_usable_group(monkeypatch, notices):
    m = _load_plugin("optional_video", "video_monitor")
    snap = AppConfigSnapshot(message_group_restrict=True)
    cfg = SimpleNamespace(bilibili_cookie="", dynamic_monitor_mapping={})
    monkeypatch.setattr(m, "get_cached_config", lambda: cfg)
    monkeypatch.setattr(
        m, "get_config_service", lambda: SimpleNamespace(get_snapshot=lambda: snap)
    )
    await m._video_monitor_startup()
    cfg.dynamic_monitor_mapping = {"42": []}
    await m._video_monitor_startup()
    cfg.dynamic_monitor_mapping["42"] = ["123"]
    await m._video_monitor_startup()
    snap.message_enabled_group_ids = ["123"]
    snap.command_aliases["video_query_latest"] = CommandAliasEntry(enabled=False)
    await m._video_monitor_startup()
    assert not notices
    snap.command_aliases["video_query_latest"].enabled = True
    await m._video_monitor_startup()
    assert len(notices) == 1 and "Cookie" in notices[0]
