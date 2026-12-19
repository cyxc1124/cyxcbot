"""Tests for extracted dynamic monitor helper modules (issue #99)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def _load_check_logic():
    # 纯函数无包内依赖，直接加载，避免替换后续命令测试要导入的插件包。
    path = ROOT / "plugins" / "dynamic_monitor" / "check_logic.py"
    spec = importlib.util.spec_from_file_location("check_logic", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dynamic(dynamic_id: int, timestamp: int = 0):
    return SimpleNamespace(id=dynamic_id, timestamp=timestamp)


def test_collect_new_dynamics_filters_by_last_id():
    check_logic = _load_check_logic()
    dynamics = [_dynamic(1), _dynamic(5), _dynamic(3)]
    assert check_logic.collect_new_dynamics(dynamics, 3) == [_dynamic(5)]


def test_compute_first_baseline_last_id_empty():
    check_logic = _load_check_logic()
    assert check_logic.compute_first_baseline_last_id([]) is None


def test_compute_first_baseline_last_id_returns_max():
    check_logic = _load_check_logic()
    dynamics = [_dynamic(10), _dynamic(42), _dynamic(7)]
    assert check_logic.compute_first_baseline_last_id(dynamics) == 42


def test_should_notify_pinned_change_requires_both_ids():
    check_logic = _load_check_logic()
    assert check_logic.should_notify_pinned_change(99, None) is False
    assert check_logic.should_notify_pinned_change(None, 42) is False
    assert check_logic.should_notify_pinned_change(99, 42) is True


def test_find_pinned_dynamic():
    check_logic = _load_check_logic()
    dynamics = [_dynamic(1), _dynamic(2), _dynamic(3)]
    assert check_logic.find_pinned_dynamic(dynamics, 2) is dynamics[1]
    assert check_logic.find_pinned_dynamic(dynamics, 9) is None
