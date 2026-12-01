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


def test_service_and_probes_follow_custom_application_ports():
    values = ("nonebot.port=18080", "webAdmin.port=18081")
    deployment = render(*values)
    config = render(*values, template="configmap")["data"]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    ports = {entry["name"]: entry["containerPort"] for entry in container["ports"]}
    assert str(ports["onebot"]) == config["port"] == "18080"
    assert str(ports["web-admin"]) == config["web_port"] == "18081"
    assert container["readinessProbe"]["httpGet"]["port"] == "web-admin"
    service = render(*values, template="service")
    assert {p["port"]: p["targetPort"] for p in service["spec"]["ports"]} == {
        8080: "onebot",
        8081: "web-admin",
    }
