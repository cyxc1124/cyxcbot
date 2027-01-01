"""Regression checks for GitHub Actions workflow architecture, permissions, and triggers."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"


def _load_workflow(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"))
    # PyYAML 1.1 parses unquoted top-level `on:` as boolean True.
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


def test_all_workflows_have_readonly_default_permissions_concurrency_and_timeouts() -> (
    None
):
    workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert len(workflow_files) == 5

    for path in workflow_files:
        wf = _load_workflow(path.name)
        perms = wf.get("permissions")
        assert isinstance(perms, dict) and perms.get("contents") == "read", (
            f"{path.name} must declare read-only top-level contents permission"
        )
        assert all(v == "read" for v in perms.values()), (
            f"{path.name} top-level permissions must be read-only: {perms}"
        )
        concurrency = wf.get("concurrency")
        assert isinstance(concurrency, dict) and concurrency.get("group"), (
            f"{path.name} must configure concurrency"
        )
        cancel = concurrency.get("cancel-in-progress")
        assert cancel is not True, (
            f"{path.name} must not unconditionally cancel-in-progress on push/release runs"
        )
        for job_id, job in wf["jobs"].items():
            if "uses" in job:
                continue
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and 0 < timeout <= 30, (
                f"{path.name}:{job_id} must set a bounded timeout-minutes"
            )


def test_build_and_push_gates_image_publish_on_ci_and_validates_push_trigger() -> None:
    wf = _load_workflow("build-and-push.yml")
    push = wf["on"]["push"]
    assert "tags" in push and "paths-ignore" not in push
    assert "pull_request" not in wf["on"]

    verify = wf["jobs"]["verify"]
    assert verify["uses"] == "./.github/workflows/ci.yml"
    assert verify["permissions"] == {"contents": "read", "pull-requests": "read"}

    publish = wf["jobs"]["build-and-push"]
    assert publish["needs"] == "verify" or "verify" in publish["needs"]
    assert publish["permissions"] == {"contents": "read", "packages": "write"}

    checkout_steps = [
        s for s in publish["steps"] if s.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkout_steps and "fetch-depth" not in checkout_steps[0].get("with", {})


def test_ci_workflow_supports_required_checks_and_fast_ruff_lint() -> None:
    wf = _load_workflow("ci.yml")
    assert "pull_request" in wf["on"] and "workflow_call" in wf["on"]
    pr_trigger = wf["on"]["pull_request"] or {}
    # No top-level paths-ignore so docs-only PRs still report CI Gate to Rulesets.
    assert "paths-ignore" not in pr_trigger
    assert "branches" not in pr_trigger

    assert "changes" in wf["jobs"]
    filter_step = next(
        s for s in wf["jobs"]["changes"]["steps"] if s.get("id") == "filter"
    )
    assert "previous_filename" in filter_step["run"]

    gate = wf["jobs"]["ci-gate"]
    assert gate["if"] == "${{ always() && !cancelled() }}"
    assert set(gate["needs"]) == {"changes", "ruff", "web", "docker"}
    assert "python" not in wf["jobs"]
    assert "PYTHON_RESULT" not in str(gate)

    ruff_job = wf["jobs"]["ruff"]
    setup_python = next(
        s
        for s in ruff_job["steps"]
        if s.get("uses", "").startswith("actions/setup-python@")
    )
    # Fast lint job must not overwrite the full requirements.txt pip cache key.
    assert "cache" not in setup_python.get("with", {})
    install_ruff = next(s for s in ruff_job["steps"] if s.get("name") == "Install Ruff")
    assert "awk -F'#'" in install_ruff["run"]
    assert any(
        step.get("run") == "python scripts/check_logging.py"
        for step in ruff_job["steps"]
    )

    web_steps = wf["jobs"]["web"]["steps"]
    commands = "\n".join(step.get("run", "") for step in web_steps)
    assert "secure_npm.cjs run lint" in commands
    assert "secure_npm.cjs run build" in commands

    docker_job = wf["jobs"]["docker"]
    build_step = next(
        s
        for s in docker_job["steps"]
        if s.get("uses", "").startswith("docker/build-push-action@")
    )
    assert build_step["with"]["push"] is False
    assert "cache-to" not in build_step["with"]


def test_ci_keeps_suites_on_the_development_machine() -> None:
    for path in WORKFLOWS_DIR.glob("*.yml"):
        for job in _load_workflow(path.name)["jobs"].values():
            for step in job.get("steps", []):
                run = step.get("run", "")
                assert not re.search(
                    r"\b(pytest|vitest|test-dev\.sh|test_windows_build\.ps1)\b"
                    r"|\b(?:npm|secure_npm\.cjs) (?:run )?test\b",
                    run,
                ), (path.name, step.get("name"))

    # The Windows packaging step used to launch pytest indirectly.
    script = (ROOT / "scripts/build-windows.ps1").read_text(encoding="utf-8")
    assert "pytest" not in script
    assert "scripts/check_tls_artifacts.py" in script


def test_windows_workflow_splits_release_permissions_and_eliminates_branch_push_builds() -> (
    None
):
    wf = _load_workflow("build-windows.yml")
    push = wf["on"]["push"]
    assert "branches" not in push
    assert push["tags"] == ["v*"]
    assert "workflow_dispatch" in wf["on"]
    assert "paths-ignore" in wf["on"]["pull_request"]

    build_job = wf["jobs"]["build-windows"]
    assert "permissions" not in build_job
    version_step = next(s for s in build_job["steps"] if s.get("id") == "version")
    assert "SAFE_BRANCH" in version_step["run"]

    release_job = wf["jobs"]["release"]
    assert release_job["needs"] == "build-windows"
    assert release_job["permissions"] == {"contents": "write"}
    assert "refs/tags/v" in release_job["if"]
    assert release_job["runs-on"] == "ubuntu-latest"
    gh_release_step = next(
        s
        for s in release_job["steps"]
        if s.get("uses", "").startswith("softprops/action-gh-release@")
    )
    assert gh_release_step["with"]["fail_on_unmatched_files"] is True

    ps_script_path = ROOT / "scripts" / "build-windows.ps1"
    ps_test_path = ROOT / "tests" / "test_windows_build.ps1"
    assert not ps_script_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not ps_test_path.read_bytes().startswith(b"\xef\xbb\xbf")

    ps_script = ps_script_path.read_text(encoding="utf-8")
    ps_test = ps_test_path.read_text(encoding="utf-8")
    match = re.search(
        r'secure_pip\.py install "pyinstaller==([\d.]+)" "tzdata==([\d.]+)"',
        ps_script,
    )
    assert match is not None, (
        "build-windows.ps1 must pin exact pyinstaller and tzdata versions"
    )
    expected_call = f"scripts/secure_pip.py install pyinstaller=={match.group(1)} tzdata=={match.group(2)}"
    assert expected_call in ps_test


def test_codeql_uses_build_mode_none_and_docs_runs_typecheck() -> None:
    codeql = _load_workflow("codeql.yml")
    steps = codeql["jobs"]["analyze"]["steps"]
    init_step = next(s for s in steps if "codeql-action/init@" in s.get("uses", ""))
    assert init_step["with"]["build-mode"] == "none"
    assert not any("autobuild" in s.get("uses", "") for s in steps)
    assert not any("npm" in s.get("run", "") for s in steps)

    docs = _load_workflow("deploy-docs.yml")
    build_run = "\n".join(s.get("run", "") for s in docs["jobs"]["build"]["steps"])
    assert "secure_npm.cjs run typecheck" in build_run
    assert "secure_npm.cjs run build" in build_run
