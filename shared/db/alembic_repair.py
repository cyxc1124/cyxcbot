"""Recover alembic_version after sync-mode schema drift.

一次性过渡代码：旧版 alembic_startup_check=False（sync 模式）会建表但把
alembic_version 清空，切到 upgrade 模式后首次启动会因 CREATE TABLE 冲突失败。
本模块仅在「表已存在但 alembic_version 空/缺」时回填推断出的 revision，让 Alembic
upgrade 只补差异。alembic_version 非空的健康库一律不动。
待所有历史部署都迁移完毕（alembic_version 均已正常）后，可整体删除本模块。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Protocol

from nonebot.log import logger
from sqlalchemy import Connection, Inspector, create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shared.db.command_schema import has_push_command
from shared.db.dispatch_schema import pending_dispatch_ddl
from shared.db.plan_failure_schema import has_plan_failure
from shared.security.database_url import mask_database_url

_SYNC_URL_PREFIXES = (
    ("sqlite+aiosqlite", "sqlite"),
    ("postgresql+asyncpg", "postgresql+psycopg"),
    ("mysql+aiomysql", "mysql+pymysql"),
    ("mysql+asyncmy", "mysql+pymysql"),
)

_ASYNC_URL_PREFIXES = (
    "postgresql+asyncpg",
    "mysql+aiomysql",
    "mysql+asyncmy",
)


class SchemaProbe(Protocol):
    def table_exists(self, table: str) -> bool: ...

    def column_exists(self, table: str, column: str) -> bool: ...

    def index_exists(self, table: str, index_name: str) -> bool: ...

    def column_string_length(self, table: str, column: str) -> int | None: ...


class _InspectorProbe:
    def __init__(self, inspector: Inspector) -> None:
        self._inspector = inspector

    def table_exists(self, table: str) -> bool:
        return table in self._inspector.get_table_names()

    def column_exists(self, table: str, column: str) -> bool:
        if not self.table_exists(table):
            return False
        return column in {col["name"] for col in self._inspector.get_columns(table)}

    def index_exists(self, table: str, index_name: str) -> bool:
        if not self.table_exists(table):
            return False
        return index_name in {
            index["name"] for index in self._inspector.get_indexes(table)
        }

    def column_string_length(self, table: str, column: str) -> int | None:
        if not self.table_exists(table):
            return None
        for col in self._inspector.get_columns(table):
            if col["name"] != column:
                continue
            length = getattr(col["type"], "length", None)
            return int(length) if length is not None else None
        return None


def sync_database_url(url: str) -> str:
    """Map async SQLAlchemy URLs to sync drivers for startup repair."""
    for async_prefix, sync_prefix in _SYNC_URL_PREFIXES:
        if url.startswith(f"{async_prefix}:"):
            return f"{sync_prefix}:{url[len(async_prefix) + 1 :]}"
    return url


def repair_url_candidates(url: str) -> list[tuple[str, bool]]:
    """Return (engine_url, use_async_engine) pairs in preference order."""
    if url.startswith("sqlite+aiosqlite:"):
        return [(sync_database_url(url), False)]
    sync_mapped = sync_database_url(url)
    if any(url.startswith(f"{prefix}:") for prefix in _ASYNC_URL_PREFIXES):
        candidates: list[tuple[str, bool]] = [(url, True)]
        if sync_mapped != url:
            candidates.append((sync_mapped, False))
        return candidates
    return [(url, False)]


def _sqlite_file_missing(sync_url: str) -> bool:
    if not sync_url.startswith("sqlite:///"):
        return False
    db_part = sync_url.removeprefix("sqlite:///").split("?", 1)[0]
    if not db_part or db_part == ":memory:":
        return True
    db_path = Path(db_part)
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    return not db_path.is_file()


def infer_alembic_revision(probe: SchemaProbe) -> str:
    """按现有表结构推断 sync 漂移库应回填的 revision。

    仅用于「旧 sync 模式遗留：表已建但 alembic_version 为空」的一次性恢复。
    sync 模式切换前的漂移库止步于 g7h8i9j0k1l2，这是推断的基础上限——但并非硬性
    冻结：若部署被回滚到仍带 alembic_startup_check=False 的旧版本并启动过一次，
    该版本之后新增迁移引入的列/表会残留，但 alembic_version 可能被再次清空
    （例如 h8 的 dynamic_enabled 列）。因此新增会改表结构的 migration 时，仍需
    在此登记其可唯一识别的表/列特征，否则 upgrade 会因重复建表/加列而启动失败。
    """
    if (
        probe.table_exists("shared_db_pushdispatchjob")
        and probe.table_exists("shared_db_pushattempt")
        and probe.table_exists("shared_db_pushdecision")
    ):
        if probe.column_exists("shared_db_pushdispatchjob", "auto_deadline_at"):
            if probe.table_exists("shared_db_pushcommand") and all(
                probe.column_exists("shared_db_pushcommand", col)
                for col in ("command_key", "request_signature", "result", "created_at")
            ):
                if probe.column_exists("shared_db_pushplantarget", "failure_recorded"):
                    return "3e7d01b5ac92"
                return "7a941ec40f63"
            return "73f05d0a29e4"
        return "6cf18ad7e0f9"
    if probe.column_exists("shared_db_pushdeliveryrecord", "counted_as_aborted"):
        return "c8b41d3a070e"
    if probe.table_exists("shared_db_pushtargetclock"):
        return "eb93d1046a76"
    if probe.table_exists("shared_db_pushsubscriptionstate"):
        return "ce792d32b461"
    if probe.table_exists("shared_db_pushplantarget"):
        return "81bb625ba103"
    if probe.table_exists("shared_db_pushqueueitem"):
        return "f2g3h4i5j6k7"
    if probe.index_exists("shared_db_aiimagecache", "ix_aiimagecache_edited_used_id"):
        return "e1f2g3h4i5j6"
    if probe.table_exists("shared_db_aiimagecache"):
        return "d0e1f2g3h4i5"
    if probe.column_exists("shared_db_livemonitorstate", "pending_notifications"):
        return "b8c9d0e1f2g3"
    if probe.column_exists("shared_db_dynamicmonitorstate", "pending_deliveries"):
        return "a7b8c9d0e1f2"
    if probe.table_exists("shared_db_officialqqsession"):
        return "z6a7b8c9d0e1"
    # y5：pending_tweet_id 加宽到 255（容纳 tweet_id#fingerprint）
    pending_len = probe.column_string_length(
        "shared_db_xmonitorstate", "pending_tweet_id"
    )
    if pending_len is not None and pending_len >= 255:
        return "y5z6a7b8c9d0"
    if probe.table_exists("shared_db_xlinkparsergrouppolicy"):
        return "x4y5z6a7b8c9"
    if probe.column_exists("shared_db_xmonitorstate", "pending_tweet_id"):
        return "w3x4y5z6a7b8"
    if probe.table_exists("shared_db_xtarget"):
        return "v2w3x4y5z6a7"
    if probe.column_exists("shared_db_linkparsergrouppolicy", "send_video_enabled"):
        return "u1v2w3x4y5z6"
    if probe.table_exists("shared_db_rustrconcustomcommandalloweduser"):
        return "t0u1v2w3x4y5"
    if probe.table_exists("shared_db_rustrconcustomcommand"):
        return "s9t0u1v2w3x4"
    if probe.table_exists("shared_db_douyinlinkparsergrouppolicy"):
        return "r8s9t0u1v2w3"
    if probe.table_exists("shared_db_rustshopitem"):
        if probe.table_exists("shared_db_ruststeambindbonusawarded"):
            if probe.column_exists("shared_db_ruststeambindbonusawarded", "steam_id"):
                return "q7r8s9t0u1v2"
            return "p6q7r8s9t0u1"
        if probe.index_exists("shared_db_rustshopitem", "uq_rust_shop_enabled_name"):
            return "o5p6q7r8s9t0"
        return "n4o5p6q7r8s9"
    if probe.column_exists("shared_db_rustcheckinrecord", "online_bonus_earned"):
        return "m3n4o5p6q7r8"
    if probe.table_exists("shared_db_ruststeambinding"):
        return "l2m3n4o5p6q7"
    if probe.table_exists("shared_db_rustrconbindingalloweduser"):
        return "k1l2m3n4o5p6"
    if probe.table_exists("shared_db_rustrcongrouppolicy"):
        return "j0k1l2m3n4o5"
    if probe.table_exists("shared_db_rustrconbinding"):
        return "i9j0k1l2m3n4"
    if probe.column_exists("shared_db_linkparsergrouppolicy", "dynamic_enabled"):
        return "h8i9j0k1l2m3"
    if probe.table_exists("shared_db_groupspecialtitleusage"):
        return "g7h8i9j0k1l2"
    if probe.table_exists("shared_db_dynamictargetuser") and not probe.table_exists(
        "shared_db_auditlog"
    ):
        return "e5f6a7b8c9d0"
    if probe.table_exists("shared_db_dynamictargetuser"):
        return "d4e5f6a7b8c9"
    if probe.table_exists("shared_db_linkparsergrouppolicy"):
        return "c3d4e5f6a7b8"
    if probe.column_exists("shared_db_dynamictarget", "at_all"):
        return "b2c3d4e5f6a7"
    return "a1b2c3d4e5f6"


def _run_repair_on_connection(conn: Connection) -> None:
    probe = _InspectorProbe(inspect(conn))
    if not probe.table_exists("shared_db_user"):
        # 全新库（或非本项目库）：交给 Alembic upgrade 正常建表 + stamp head。
        return

    if probe.table_exists("alembic_version"):
        current = conn.execute(
            text("SELECT version_num FROM alembic_version LIMIT 1")
        ).first()
        if current is not None:
            # 非空即为新代码正常 upgrade 出来的健康库，交给 Alembic，勿覆盖（否则可能降级）。
            return
    else:
        conn.execute(
            text(
                "CREATE TABLE alembic_version ("
                "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )

    inspector = inspect(conn)
    pending = pending_dispatch_ddl(inspector)
    has_push_command(inspector)
    has_plan_failure(inspector)
    inferred = infer_alembic_revision(probe)
    # 三表建完也可能尚未回填决定。空标记且仍有回填来源时，让 Alembic
    # 重放幂等迁移，避免仅凭表名跳过数据恢复。
    if (
        inferred == "6cf18ad7e0f9"
        and conn.execute(
            text("""
        SELECT 1 FROM shared_db_pushqueueitem WHERE status='ignored'
        UNION ALL SELECT 1 FROM shared_db_pushqueuetarget WHERE status IN ('sent', 'skipped')
        UNION ALL SELECT 1 FROM shared_db_pushdeliveryrecord WHERE action='ignore' AND outcome='ignored'
        LIMIT 1
    """)
        ).first()
    ):
        inferred = "c8b41d3a070e"
    if pending and probe.column_exists(
        "shared_db_pushdeliveryrecord", "counted_as_aborted"
    ):
        inferred = "c8b41d3a070e"
    conn.execute(
        text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
        {"revision": inferred},
    )
    logger.warning(
        "检测到 sync 模式遗留（表已存在但 alembic_version 为空），已标记为 {}，"
        "后续由 Alembic upgrade 补齐差异",
        inferred,
    )


def _repair_sync(url: str) -> None:
    engine: Engine | None = None
    try:
        engine = create_engine(url, pool_pre_ping=True)
        with engine.begin() as conn:
            _run_repair_on_connection(conn)
    finally:
        if engine is not None:
            engine.dispose()


async def _repair_async(url: str) -> None:
    engine: AsyncEngine | None = None
    try:
        engine = create_async_engine(url, pool_pre_ping=True)
        async with engine.begin() as conn:
            await conn.run_sync(_run_repair_on_connection)
    finally:
        if engine is not None:
            await engine.dispose()


def repair_alembic_version_if_needed(url: str) -> None:
    """sync 模式可能留下表但清空 alembic_version；补齐版本号以便 upgrade 不重复建表。"""
    sync_url = sync_database_url(url)
    if _sqlite_file_missing(sync_url):
        return

    candidates = repair_url_candidates(url)
    for index, (candidate_url, use_async) in enumerate(candidates):
        try:
            if use_async:
                asyncio.run(_repair_async(candidate_url))
            else:
                _repair_sync(candidate_url)
            return
        except (ImportError, ModuleNotFoundError, SQLAlchemyError) as exc:
            is_last = index == len(candidates) - 1
            if is_last:
                logger.opt(exception=True).warning(
                    "无法连接数据库或修复 alembic_version（最后尝试 {}），跳过自动标记: {}",
                    mask_database_url(candidate_url),
                    exc,
                )
            else:
                logger.debug(
                    "alembic repair 使用 {} 失败，尝试下一种连接方式: {}",
                    mask_database_url(candidate_url),
                    exc,
                )


# ponytail: URL 归一化仅覆盖文档/Helm 中的常见写法
assert sync_database_url("sqlite+aiosqlite:///data/cyxcbot.db") == (
    "sqlite:///data/cyxcbot.db"
)
assert sync_database_url("postgresql+asyncpg://u:p@h/db") == (
    "postgresql+psycopg://u:p@h/db"
)
assert repair_url_candidates("postgresql+asyncpg://u:p@h/db") == [
    ("postgresql+asyncpg://u:p@h/db", True),
    ("postgresql+psycopg://u:p@h/db", False),
]
assert repair_url_candidates("postgresql+psycopg://u:p@h/db") == [
    ("postgresql+psycopg://u:p@h/db", False),
]
