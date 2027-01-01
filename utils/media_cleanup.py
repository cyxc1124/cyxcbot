"""Best-effort cleanup of request-owned files, with one path-free diagnostic."""

from __future__ import annotations

import shutil
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

from nonebot.log import logger

type _Failures = dict[Path, tuple[str, int | None]]

_failures: ContextVar[_Failures | None] = ContextVar("media_cleanup", default=None)


@contextmanager
def _collect() -> Iterator[_Failures]:
    # 下载、转码及回复共享一次汇总。单独调用下载器时，在最外层清理结束后报告。
    active = _failures.get()
    if active is not None:
        yield active
        return

    failures: _Failures = {}
    with _failures.set(failures):
        try:
            yield failures
        finally:
            if failures:
                reasons = Counter(reason for reason, _ in failures.values())
                _, first = next(iter(failures.values()))
                logger.warning(
                    "临时媒体清理失败 {} 项，{}{}",
                    len(failures),
                    "，".join(f"{reason} × {n}" for reason, n in reasons.items()),
                    f"，首项在对应清理批次中的序号={first}"
                    if first is not None
                    else "",
                )


@asynccontextmanager
async def media_cleanup_scope() -> AsyncIterator[None]:
    with _collect():
        yield


def remove_media_files(stage: str, paths: Iterable[Path]) -> None:
    with _collect() as failures:
        for index, path in enumerate(paths, 1):
            try:
                path.unlink(missing_ok=True)
            except Exception as exc:
                failures[path] = (f"{stage} {type(exc).__name__}", index)
            else:
                failures.pop(path, None)


def remove_owned_directory(stage: str, directory: Path) -> None:
    """Only for a temporary directory created and owned by this download."""
    with _collect() as failures:

        def failed(_func, path, exc):
            failures[Path(path)] = (f"{stage} {type(exc).__name__}", None)

        try:
            shutil.rmtree(directory, onexc=failed)
        except Exception as exc:
            failed(None, directory, exc)
