"""Recover alembic_version after sync-mode schema drift.

一次性过渡代码：旧版 alembic_startup_check=False（sync 模式）会建表但把
alembic_version 清空，切到 upgrade 模式后首次启动会因 CREATE TABLE 冲突失败。
本模块回填空缺的 revision，并续做 SQLite 非事务 DDL 中断的 6cf 迁移。
alembic_version 非空的健康库一律不动。
待所有历史部署都迁移完毕（alembic_version 均已正常）后，可整体删除本模块。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Protocol
from urllib.request import url2pathname

from nonebot.log import logger
from sqlalchemy import Connection, Inspector, Table, create_engine, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shared.db.command_schema import has_push_command
from shared.db.dispatch_schema import (
    ATTEMPT,
    DECISION,
    DECISIONS,
    JOB,
    pending_dispatch_ddl,
)
from shared.db.dynamic_id_schema import COLUMNS as DYNAMIC_IDS
from shared.db.dynamic_id_schema import wide_dynamic_ids
from shared.db.plan_evidence_schema import (
    EVIDENCE_COLUMNS,
    EXECUTION_INDEX,
    PLAN,
    RECORD,
    evidence_schema,
)
from shared.db.plan_failure_schema import has_plan_failure, has_terminal_rejection
from shared.db.queue_history_schema import has_queue_history_index
from shared.db.redemption_schema import has_shop_redemption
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
    def has_queue_history_index(self) -> bool: ...

    def has_shop_redemption(self) -> bool: ...

    def has_wide_dynamic_ids(self) -> bool: ...

    def table_exists(self, table: str) -> bool: ...

    def column_exists(self, table: str, column: str) -> bool: ...

    def index_exists(self, table: str, index_name: str) -> bool: ...

    def column_string_length(self, table: str, column: str) -> int | None: ...


class _InspectorProbe:
    def __init__(self, inspector: Inspector) -> None:
        self._inspector = inspector

    def has_wide_dynamic_ids(self) -> bool:
        return wide_dynamic_ids(self._inspector) == DYNAMIC_IDS.keys()

    def has_shop_redemption(self) -> bool:
        return has_shop_redemption(self._inspector)

    def has_queue_history_index(self) -> bool:
        return has_queue_history_index(self._inspector)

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


def sqlite_file_path(url: str) -> Path | None:
    """Resolve the local file used by SQLAlchemy. SQLite memory URIs have no path."""
    if not url.startswith(("sqlite:///", "sqlite+aiosqlite:///")):
        return None
    parsed = make_url(url)
    name = parsed.database
    if not name or name == ":memory:":
        return None
    if name.startswith("file:") and str(parsed.query.get("uri", "")).lower() in (
        "true",
        "yes",
        "on",
        "1",
        "y",
        "t",
    ):
        if parsed.query.get("mode") == "memory":
            return None
        name = url2pathname(name, require_scheme=True)
        if not name or name == ":memory:":
            return None
    return Path(name)


def _sqlite_file_missing(sync_url: str) -> bool:
    if not sync_url.startswith("sqlite:///"):
        return False
    path = sqlite_file_path(sync_url)
    if path is None:
        # A named shared memory URI can already have settings on another connection.
        return not sync_url.startswith("sqlite:///file:")
    return not path.is_file()


def infer_alembic_revision(probe: SchemaProbe) -> str:
    """按现有表结构推断 sync 漂移库应回填的 revision。

    仅用于「旧 sync 模式遗留：表已建但 alembic_version 为空」的一次性恢复。
    sync 模式切换前的漂移库止步于 g7h8i9j0k1l2，这是推断的基础上限——但并非硬性
    冻结：若部署被回滚到仍带 alembic_startup_check=False 的旧版本并启动过一次，
    该版本之后新增迁移引入的列/表会残留，但 alembic_version 可能被再次清空
    （例如 h8 的 dynamic_enabled 列）。因此新增会改表结构的 migration 时，仍需
    在此登记其可唯一识别的表/列特征，否则 upgrade 会因重复建表/加列而启动失败。
    """
    if all(probe.table_exists(table) for table in (JOB, ATTEMPT, DECISION)):
        if not probe.column_exists(JOB, "auto_deadline_at"):
            return "6cf18ad7e0f9"
        if not all(
            probe.column_exists("shared_db_pushcommand", col)
            for col in ("command_key", "request_signature", "result", "created_at")
        ):
            return "73f05d0a29e4"
        if not probe.column_exists(PLAN, "failure_recorded"):
            return "7a941ec40f63"
        if all(
            probe.column_exists(table, col) for table, col in EVIDENCE_COLUMNS
        ) and probe.index_exists(RECORD, EXECUTION_INDEX):
            if not probe.column_exists(PLAN, "terminal_rejected"):
                return "4bcf829e01d7"
            if not probe.has_wide_dynamic_ids():
                return "16211a17a54e"
            if not probe.has_shop_redemption():
                return "bf23e378ab04"
            return "718c49e6f23d" if probe.has_queue_history_index() else "ab239f12c805"
        return "3e7d01b5ac92"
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


def _resume_dispatch(conn: Connection, probe: SchemaProbe, *, stamped: bool) -> None:
    # 旧版 6cf 会无条件建表。SQLite 的 DDL 可早于回填决定及版本更新提交。
    if (
        not probe.column_exists(RECORD, "counted_as_aborted")
        or not probe.table_exists(PLAN)
        or not probe.table_exists(JOB)
        or (probe.table_exists(DECISION) and not probe.table_exists(ATTEMPT))
    ):
        raise RuntimeError("迁移 6cf18ad7e0f9 缺少前置结构，请核对数据库")
    pending = pending_dispatch_ddl(inspect(conn))
    later = probe.column_exists(JOB, "auto_deadline_at")
    if later and (stamped or any(isinstance(obj, Table) for obj in pending)):
        raise RuntimeError("迁移 6cf18ad7e0f9 与后续迁移结构不一致，请核对数据库")
    for obj in pending:
        obj.create(conn)
    if not later:
        migration = import_module("shared.db.migrations.6cf18ad7e0f9_push_dispatch")
        migration._restore_decisions(conn, DECISIONS)


def _run_repair_on_connection(conn: Connection) -> str | None:
    """在调用方的事务中执行修复，只返回提交成功后应记录的消息。"""
    inspector = inspect(conn)
    probe = _InspectorProbe(inspector)
    if not probe.table_exists("shared_db_user"):
        # 全新库（或非本项目库）：交给 Alembic upgrade 正常建表 + stamp head。
        return

    has_version = probe.table_exists("alembic_version")
    versions = (
        conn.scalars(text("SELECT version_num FROM alembic_version")).all()
        if has_version
        else []
    )
    if versions and not (
        versions == ["c8b41d3a070e"]
        and conn.dialect.name == "sqlite"
        and probe.table_exists(JOB)
    ):
        return

    commands = has_push_command(inspector)
    failure = has_plan_failure(inspector)
    rejection = has_terminal_rejection(inspector)
    evidence, _ = evidence_schema(inspector)
    if (commands or failure or rejection or evidence) and not probe.column_exists(
        JOB, "auto_deadline_at"
    ):
        raise RuntimeError("无法确认迁移 6cf18ad7e0f9 是否完成，后续迁移结构不一致")
    if any(probe.table_exists(table) for table in (JOB, ATTEMPT, DECISION)):
        _resume_dispatch(conn, probe, stamped=bool(versions))
        probe = _InspectorProbe(inspect(conn))

    if versions:
        conn.execute(
            text(
                "UPDATE alembic_version SET version_num='6cf18ad7e0f9' "
                "WHERE version_num='c8b41d3a070e'"
            )
        )
        return (
            "已补齐 SQLite 中断的推送调度迁移 6cf18ad7e0f9，后续由 Alembic upgrade 继续"
        )

    inferred = infer_alembic_revision(probe)
    if conn.dialect.name == "sqlite" and inferred in ("e1f2g3h4i5j6", "f2g3h4i5j6k7"):
        # 队列主表仅是本次迁移的第三张表，不能据此跳过其余 DDL。
        migration = import_module(
            "shared.db.migrations.f2g3h4i5j6k7_add_push_queue_tables"
        )
        if migration.pending_sqlite_ddl(conn):
            inferred = "e1f2g3h4i5j6"
    if not has_version:
        conn.execute(
            text(
                "CREATE TABLE alembic_version ("
                "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
    conn.execute(
        text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
        {"revision": inferred},
    )
    return (
        f"检测到 sync 模式遗留（表已存在但 alembic_version 为空），已标记为 {inferred}，"
        "后续由 Alembic upgrade 补齐差异"
    )


def _repair_sync(url: str, before_repair: Callable[[Connection], None] | None) -> None:
    engine: Engine | None = None
    try:
        engine = create_engine(url, pool_pre_ping=True)
        with engine.begin() as conn:
            if before_repair:
                before_repair(conn)
            message = _run_repair_on_connection(conn)
        if message:
            logger.warning("{}", message)
    finally:
        if engine is not None:
            engine.dispose()


async def _repair_async(
    url: str, before_repair: Callable[[Connection], None] | None
) -> None:
    engine: AsyncEngine | None = None
    try:
        engine = create_async_engine(url, pool_pre_ping=True)
        async with engine.begin() as conn:
            if before_repair:
                await conn.run_sync(before_repair)
            message = await conn.run_sync(_run_repair_on_connection)
        if message:
            logger.warning("{}", message)
    finally:
        if engine is not None:
            await engine.dispose()


def repair_alembic_version_if_needed(
    url: str, *, before_repair: Callable[[Connection], None] | None = None
) -> None:
    """修复空版本标记或中断的 SQLite 调度迁移，避免升级时重复建表。"""
    sync_url = sync_database_url(url)
    if _sqlite_file_missing(sync_url):
        return

    candidates = repair_url_candidates(url)
    for index, (candidate_url, use_async) in enumerate(candidates):
        try:
            if use_async:
                asyncio.run(_repair_async(candidate_url, before_repair))
            else:
                _repair_sync(candidate_url, before_repair)
            return
        except (ImportError, ModuleNotFoundError, SQLAlchemyError) as exc:
            is_last = index == len(candidates) - 1
            if is_last:
                logger.warning(
                    "无法连接数据库或修复 alembic_version（最后尝试 {}），跳过自动标记: {}",
                    mask_database_url(candidate_url),
                    type(exc).__name__,
                )
            else:
                logger.debug(
                    "alembic repair 使用 {} 失败，尝试下一种连接方式: {}",
                    mask_database_url(candidate_url),
                    type(exc).__name__,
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
