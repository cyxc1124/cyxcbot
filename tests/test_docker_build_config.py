"""Regression checks for Dockerfile layer caching and .dockerignore coverage."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"

DYNAMIC_BUILD_ARGS = (
    "GIT_TAG",
    "GIT_COMMIT",
    "GIT_BRANCH",
    "BUILD_TIME",
    "BUILD_NUMBER",
    "REACT_VERSION",
    "TAILWIND_VERSION",
)


def _split_stages(text: str) -> list[str]:
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if re.match(r"^FROM\s+", line)]
    assert len(starts) == 3, f"Expected 3 stages in Dockerfile, got {len(starts)}"
    stages = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        stages.append("\n".join(lines[start:end]))
    return stages


def test_runtime_stage_places_dynamic_metadata_after_expensive_layers() -> None:
    _, _, runtime = _split_stages(DOCKERFILE.read_text(encoding="utf-8"))

    apt_pos = runtime.index("RUN apt-get update")
    playwright_pos = runtime.index("RUN python scripts/playwright_install.py")
    shared_pos = runtime.index("COPY shared/ ./shared/")
    tls_check_pos = runtime.index("RUN python scripts/check_tls_artifacts.py")
    bot_pos = runtime.index("COPY bot.py ./")
    web_dist_pos = runtime.index("COPY --from=web-builder /app/web/dist ./web/dist")

    assert (
        apt_pos < playwright_pos < shared_pos < tls_check_pos < bot_pos < web_dist_pos
    )

    for arg in DYNAMIC_BUILD_ARGS:
        match = re.search(rf"^ARG\s+{arg}\b", runtime, re.MULTILINE)
        assert match is not None, f"Missing runtime ARG {arg}"
        assert match.start() > web_dist_pos, (
            f"Dynamic ARG {arg} placed before cache-sensitive runtime layers"
        )

    assert runtime.count("TZ=Asia/Shanghai") == 1
    assert not re.search(r"^COPY\s+\.\s+\.", runtime, re.MULTILINE), (
        "Runtime stage should copy required files explicitly instead of COPY . ."
    )
    lockfile_pos = runtime.index("COPY web/package-lock.json ./web/package-lock.json")
    assert lockfile_pos > tls_check_pos


def test_web_builder_places_dynamic_metadata_after_npm_ci() -> None:
    web_builder, _, _ = _split_stages(DOCKERFILE.read_text(encoding="utf-8"))
    npm_ci_pos = web_builder.index("RUN node ../scripts/secure_npm.cjs ci")
    npm_build_pos = web_builder.index("RUN node ../scripts/secure_npm.cjs run build")

    for arg in ("GIT_TAG", "GIT_COMMIT", "GIT_BRANCH", "BUILD_TIME"):
        match = re.search(rf"^ARG\s+{arg}\b", web_builder, re.MULTILINE)
        assert match is not None, f"Missing web-builder ARG {arg}"
        assert npm_ci_pos < match.start() < npm_build_pos, (
            f"web-builder ARG {arg} should sit between npm ci and npm run build"
        )


def test_dockerignore_excludes_local_state_and_non_runtime_trees() -> None:
    entries = {
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    required = {
        ".venv/",
        "data/",
        "*.db",
        "*.sqlite",
        "*.sqlite3",
        "docs/",
        "deploy/",
        "hooks/",
        "cyxcbot.spec",
        ".codegraph/",
        ".ruff_cache/",
        "web/node_modules/",
        "web/dist/",
    }
    missing = required - entries
    assert not missing, f".dockerignore is missing required exclusions: {missing}"

    forbidden = {"web/", "scripts/", "shared/", "admin/", "plugins/", "utils/"}
    overlap = forbidden & entries
    assert not overlap, f".dockerignore must not exclude build inputs: {overlap}"
