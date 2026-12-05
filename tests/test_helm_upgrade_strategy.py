"""Regression checks for Helm deployment configuration."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


def render(*values: str, template: str = "deployment"):
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("Helm is required to render the chart")
    chart = Path(__file__).resolve().parents[1] / "deploy" / "helm"
    cmd = [
        helm,
        "template",
        "audit",
        str(chart),
        "--set",
        "secret.name=existing-secret",
    ]
    for value in values:
        cmd += ["--set", value]
    cmd += ["--show-only", f"templates/{template}.yaml"]
    return yaml.safe_load(subprocess.check_output(cmd, text=True))


def test_default_rollout_releases_the_old_pod_before_starting_the_new_one():
    assert render()["spec"]["strategy"] == {"type": "Recreate"}
