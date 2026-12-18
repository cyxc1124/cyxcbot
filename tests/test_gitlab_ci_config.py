"""Regression checks for GitLab Kaniko pipeline and dependency update config."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which("sh")


def _run_kaniko(tmp_path: Path, extra_env: dict[str, str]) -> list[str]:
    assert SH is not None
    tmp_path.mkdir(parents=True, exist_ok=True)
    args_file = tmp_path / "kaniko-args.txt"
    fake_executor = tmp_path / "fake-kaniko.sh"
    fake_executor.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{args_file}"\n',
        encoding="utf-8",
    )
    fake_executor.chmod(fake_executor.stat().st_mode | stat.S_IXUSR)

    config_dir = tmp_path / "docker-config"
    env = {
        "PATH": os.environ["PATH"],
        "KANIKO_CONFIG_DIR": str(config_dir),
        "KANIKO_EXECUTOR": str(fake_executor),
        "CI_PROJECT_DIR": str(ROOT),
        "CI_REGISTRY": "registry.gitlab.cyxc.club",
        "CI_REGISTRY_IMAGE": "registry.gitlab.cyxc.club/cyxc1124/cyxcbot",
        "CI_REGISTRY_USER": "gitlab-ci-token",
        "CI_REGISTRY_PASSWORD": "test-token",
        "CI_COMMIT_SHA": "abcdef1234567890",
        "CI_COMMIT_SHORT_SHA": "abcdef12",
        "CI_JOB_STARTED_AT": "2026-12-18T12:00:00Z",
        "CI_PIPELINE_IID": "42",
        **extra_env,
    }
    result = subprocess.run(
        [SH, str(ROOT / "scripts" / "kaniko-build.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Destinations:" in result.stdout
    return args_file.read_text(encoding="utf-8").splitlines()


def test_gitlab_ci_only_builds_release_tags_or_manual_runs() -> None:
    cfg = yaml.safe_load((ROOT / ".gitlab-ci.yml").read_text(encoding="utf-8"))
    assert cfg["stages"] == ["build"]
    assert set(cfg["workflow"]["rules"][0].keys()) == {"if"}
    rule_exprs = [r["if"] for r in cfg["workflow"]["rules"]]
    assert "$CI_COMMIT_TAG =~ /^v.+/" in rule_exprs
    assert all("merge_request_event" not in expr for expr in rule_exprs)

    job_keys = {
        k for k in cfg if k not in {"workflow", "default", "stages", "variables"}
    }
    assert job_keys == {"build"}
    assert cfg["build"]["resource_group"] == "kaniko-build"


@pytest.mark.skipif(
    sys.platform == "win32" or SH is None,
    reason="kaniko-build.sh requires a POSIX sh runtime",
)
def test_kaniko_passes_frontend_versions_and_updates_latest_only_for_stable_tags(
    tmp_path: Path,
) -> None:
    lock = json.loads((ROOT / "web" / "package-lock.json").read_text(encoding="utf-8"))
    expected_react = lock["packages"]["node_modules/react"]["version"]
    expected_tailwind = lock["packages"]["node_modules/tailwindcss"]["version"]

    stable_args = _run_kaniko(
        tmp_path / "stable",
        {"CI_COMMIT_TAG": "v3.3.5", "CI_COMMIT_REF_SLUG": "v3-3-5"},
    )
    assert f"REACT_VERSION={expected_react}" in stable_args
    assert f"TAILWIND_VERSION={expected_tailwind}" in stable_args
    assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:v3.3.5" in stable_args
    assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:abcdef12" in stable_args
    assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:latest" in stable_args

    for non_stable_tag, slug in (
        ("v3.4.0-rc.1", "v3-4-0-rc-1"),
        ("v3.4.0rc1", "v3-4-0rc1"),
        ("vtest", "vtest"),
    ):
        args = _run_kaniko(
            tmp_path / slug,
            {"CI_COMMIT_TAG": non_stable_tag, "CI_COMMIT_REF_SLUG": slug},
        )
        assert f"registry.gitlab.cyxc.club/cyxc1124/cyxcbot:{non_stable_tag}" in args
        assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:latest" not in args

    branch_args = _run_kaniko(
        tmp_path / "branch",
        {
            "CI_COMMIT_BRANCH": "develop",
            "CI_DEFAULT_BRANCH": "main",
            "CI_COMMIT_REF_SLUG": "develop",
        },
    )
    assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:develop" in branch_args
    assert "registry.gitlab.cyxc.club/cyxc1124/cyxcbot:latest" not in branch_args


def test_dependabot_covers_docs_and_renovate_config_is_removed() -> None:
    assert not (ROOT / "renovate.json").exists()

    cfg = yaml.safe_load(
        (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    targets = {(u["package-ecosystem"], u["directory"]) for u in cfg["updates"]}
    assert ("pip", "/") in targets
    assert ("npm", "/web") in targets
    assert ("npm", "/docs") in targets
    assert ("github-actions", "/") in targets
    assert ("docker", "/") in targets
    assert all(u["target-branch"] == "develop" for u in cfg["updates"])
