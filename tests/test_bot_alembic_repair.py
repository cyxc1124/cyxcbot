"""Tests for shared.db.alembic_repair helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

from shared.db.alembic_repair import (
    _InspectorProbe,
    infer_alembic_revision,
    repair_alembic_version_if_needed,
    repair_url_candidates,
    sync_database_url,
)


def _create_base_schema(conn) -> None:
    conn.execute(
        text(
            "CREATE TABLE alembic_version ("
            "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
        )
    )
    conn.execute(text("CREATE TABLE shared_db_user (id INTEGER PRIMARY KEY)"))
    conn.execute(
        text(
            "CREATE TABLE shared_db_dynamictarget ("
            "id INTEGER PRIMARY KEY, at_all BOOLEAN)"
        )
    )


def test_dynamic_pending_migration_preserves_rows_and_repair_detects_revision():
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "shared/db/migrations/a7b8c9d0e1f2_add_dynamic_pending_delivery.py"
        )
    )
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_dynamicmonitorstate (uid TEXT PRIMARY KEY, last_dynamic_id INTEGER NOT NULL)"
            )
        )
        conn.execute(
            text("INSERT INTO shared_db_dynamicmonitorstate VALUES ('111', 100)")
        )
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
        assert conn.execute(
            text(
                "SELECT uid, last_dynamic_id, pending_deliveries FROM shared_db_dynamicmonitorstate"
            )
        ).one() == ("111", 100, "[]")
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == "a7b8c9d0e1f2"
        with Operations.context(MigrationContext.configure(conn)):
            migration["downgrade"]()
        assert conn.execute(
            text("SELECT uid, last_dynamic_id FROM shared_db_dynamicmonitorstate")
        ).one() == ("111", 100)
        assert not _InspectorProbe(inspect(conn)).column_exists(
            "shared_db_dynamicmonitorstate", "pending_deliveries"
        )
    engine.dispose()


def test_sync_database_url_maps_async_drivers() -> None:
    assert sync_database_url("mysql+aiomysql://u:p@h/db") == (
        "mysql+pymysql://u:p@h/db"
    )


def test_repair_url_candidates_prefers_async_driver_for_asyncpg() -> None:
    assert repair_url_candidates("postgresql+asyncpg://u:p@h/db") == [
        ("postgresql+asyncpg://u:p@h/db", True),
        ("postgresql+psycopg://u:p@h/db", False),
    ]


def test_repair_falls_back_to_async_when_sync_driver_missing(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "async-fallback.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
    engine.dispose()

    async_url = f"sqlite+aiosqlite:///{db_path}"
    with (
        patch(
            "shared.db.alembic_repair.repair_url_candidates",
            return_value=[
                ("postgresql+psycopg://missing/db", False),
                (async_url, True),
            ],
        ),
        patch(
            "shared.db.alembic_repair._repair_sync",
            side_effect=ModuleNotFoundError("psycopg"),
        ) as sync_repair,
    ):
        repair_alembic_version_if_needed("postgresql+asyncpg://u:p@h/db")

    sync_repair.assert_called_once()
    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("b2c3d4e5f6a7",)


def test_infer_revision_detects_h8_dynamic_enabled_column() -> None:
    """h8 列已存在但 alembic_version 被清空时，不得再推断为 g7。"""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy ("
                "group_id TEXT PRIMARY KEY, video_enabled BOOLEAN, "
                "live_enabled BOOLEAN, dynamic_enabled BOOLEAN NOT NULL DEFAULT 0, "
                "updated_at TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_groupspecialtitleusage (id INTEGER PRIMARY KEY)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "h8i9j0k1l2m3"
    engine.dispose()


def test_repair_stamps_h8_when_dynamic_enabled_column_exists(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "h8-schema.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy ("
                "group_id TEXT PRIMARY KEY, video_enabled BOOLEAN, "
                "live_enabled BOOLEAN, dynamic_enabled BOOLEAN NOT NULL DEFAULT 0, "
                "updated_at TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_groupspecialtitleusage (id INTEGER PRIMARY KEY)"
            )
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("h8i9j0k1l2m3",)


def test_infer_revision_caps_at_pre_switch_head() -> None:
    """推断上限冻结在切换前 head（g7）：建到 g7 的漂移库应推断为 g7。"""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text("CREATE TABLE shared_db_dynamictargetuser (id INTEGER PRIMARY KEY)")
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy (group_id TEXT PRIMARY KEY)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_groupspecialtitleusage (id INTEGER PRIMARY KEY)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "g7h8i9j0k1l2"
    engine.dispose()


def test_repair_leaves_populated_alembic_version_untouched(tmp_path: Path) -> None:
    """alembic_version 非空即视为健康库，repair 一律不动（交给 Alembic 处理）。"""
    db_path = tmp_path / "populated.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text("CREATE TABLE shared_db_dynamictargetuser (id INTEGER PRIMARY KEY)")
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy (group_id TEXT PRIMARY KEY)"
            )
        )
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES ('c3d4e5f6a7b8')")
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("c3d4e5f6a7b8",)


def test_repair_stamps_empty_alembic_version(tmp_path: Path) -> None:
    """sync 漂移库（表建到 g7、alembic_version 空）应回填为 g7。"""
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text("CREATE TABLE shared_db_dynamictargetuser (id INTEGER PRIMARY KEY)")
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy (group_id TEXT PRIMARY KEY)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE shared_db_groupspecialtitleusage (id INTEGER PRIMARY KEY)"
            )
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("g7h8i9j0k1l2",)


def test_repair_leaves_unknown_alembic_version_untouched(tmp_path: Path) -> None:
    """库被更新版本升级过（版本号本代码未知）时不得崩溃，也不得回改版本号。"""
    db_path = tmp_path / "future.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES ('zz_future_rev')")
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("zz_future_rev",)


def test_repair_creates_alembic_version_table_when_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "no-version.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE shared_db_user (id INTEGER PRIMARY KEY)"))
        conn.execute(
            text(
                "CREATE TABLE shared_db_dynamictarget (id INTEGER PRIMARY KEY, at_all BOOLEAN)"
            )
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("b2c3d4e5f6a7",)


def _create_rust_shop_table(conn) -> None:
    conn.execute(
        text(
            "CREATE TABLE shared_db_rustshopitem ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, item_id TEXT NOT NULL, "
            "points_cost INTEGER NOT NULL, enabled BOOLEAN NOT NULL DEFAULT 1, "
            "sort_order INTEGER NOT NULL DEFAULT 0, created_at TEXT, updated_at TEXT)"
        )
    )


def test_infer_revision_detects_o5_enabled_name_index() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _create_rust_shop_table(conn)
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_rust_shop_enabled_name "
                "ON shared_db_rustshopitem (name) WHERE enabled = 1"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "o5p6q7r8s9t0"
    engine.dispose()


def test_infer_revision_rust_shop_table_without_index_is_n4() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _create_rust_shop_table(conn)
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "n4o5p6q7r8s9"
    engine.dispose()


def test_repair_stamps_o5_when_enabled_name_index_exists(tmp_path: Path) -> None:
    db_path = tmp_path / "o5-schema.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        _create_base_schema(conn)
        _create_rust_shop_table(conn)
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_rust_shop_enabled_name "
                "ON shared_db_rustshopitem (name) WHERE enabled = 1"
            )
        )
    engine.dispose()

    repair_alembic_version_if_needed(f"sqlite+aiosqlite:///{db_path}")

    verify = create_engine(f"sqlite:///{db_path}")
    with verify.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM alembic_version")).first()
    verify.dispose()
    assert revision == ("o5p6q7r8s9t0",)


def test_infer_revision_detects_custom_command_table() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_rustrconcustomcommand ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "s9t0u1v2w3x4"
    engine.dispose()


def test_infer_revision_detects_custom_command_allowed_users_table() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_rustrconcustomcommandalloweduser ("
                "id INTEGER PRIMARY KEY, command_id INTEGER NOT NULL, "
                "user_id TEXT NOT NULL)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "t0u1v2w3x4y5"
    engine.dispose()


def test_infer_revision_detects_send_video_enabled_column() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_linkparsergrouppolicy ("
                "group_id TEXT PRIMARY KEY, "
                "send_video_enabled BOOLEAN NOT NULL)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "u1v2w3x4y5z6"
    engine.dispose()


def test_infer_revision_detects_widened_pending_tweet_id() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_xmonitorstate ("
                "username TEXT PRIMARY KEY, "
                "pending_tweet_id VARCHAR(255))"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "y5z6a7b8c9d0"
    engine.dispose()


def test_infer_revision_pending_tweet_id_32_is_w3() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_xmonitorstate ("
                "username TEXT PRIMARY KEY, "
                "pending_tweet_id VARCHAR(32))"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "w3x4y5z6a7b8"
    engine.dispose()


def test_infer_revision_detects_official_qq_session() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_officialqqsession ("
                "openid TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL, "
                "name TEXT NOT NULL, "
                "last_seen DATETIME NOT NULL)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "z6a7b8c9d0e1"
    engine.dispose()


def test_infer_revision_detects_ai_image_cache() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_aiimagecache ("
                "id INTEGER PRIMARY KEY, sha256 VARCHAR(64) NOT NULL UNIQUE)"
            )
        )
    assert infer_alembic_revision(_InspectorProbe(inspect(engine))) == "d0e1f2g3h4i5"
    engine.dispose()


def test_live_pending_migration_and_revision_repair():
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "shared/db/migrations/b8c9d0e1f2g3_add_live_pending_notifications.py"
        )
    )
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE shared_db_livemonitorstate (room_id TEXT PRIMARY KEY, previous_status TEXT)"
            )
        )
        conn.execute(
            text("INSERT INTO shared_db_livemonitorstate VALUES ('111', 'LIVE')")
        )
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
        assert conn.execute(
            text(
                "SELECT room_id, previous_status, pending_notifications FROM shared_db_livemonitorstate"
            )
        ).one() == ("111", "LIVE", "{}")
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == "b8c9d0e1f2g3"
        with Operations.context(MigrationContext.configure(conn)):
            migration["downgrade"]()
        assert conn.execute(
            text("SELECT room_id, previous_status FROM shared_db_livemonitorstate")
        ).one() == ("111", "LIVE")
    engine.dispose()


def test_ai_image_cache_prune_migration_and_revision_repair():
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revisions = Path(__file__).resolve().parents[1] / "shared/db/migrations"
    cache_table = runpy.run_path(str(revisions / "d0e1f2g3h4i5_add_ai_image_cache.py"))
    new_index = runpy.run_path(
        str(revisions / "e1f2g3h4i5j6_index_ai_image_cache_prune.py")
    )
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        cache_table["upgrade"]()
        previous = "d0e1f2g3h4i5"
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == previous
        new_index["upgrade"]()
        assert (
            infer_alembic_revision(_InspectorProbe(inspect(conn)))
            == new_index["revision"]
        )
        steps = conn.execute(
            text(
                "EXPLAIN QUERY PLAN SELECT id FROM shared_db_aiimagecache "
                "WHERE edited_at IS NULL ORDER BY used_at DESC, id DESC LIMIT -1 OFFSET 500"
            )
        ).all()
        assert any("ix_aiimagecache_edited_used_id" in step[3] for step in steps)
        assert all("TEMP B-TREE" not in step[3] for step in steps)
        new_index["downgrade"]()
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == previous
    engine.dispose()


def test_push_queue_migration_and_revision_repair() -> None:
    import runpy

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revisions = Path(__file__).resolve().parents[1] / "shared/db/migrations"
    cache_table = runpy.run_path(str(revisions / "d0e1f2g3h4i5_add_ai_image_cache.py"))
    cache_index = runpy.run_path(
        str(revisions / "e1f2g3h4i5j6_index_ai_image_cache_prune.py")
    )
    push_tables = runpy.run_path(
        str(revisions / "f2g3h4i5j6k7_add_push_queue_tables.py")
    )
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        cache_table["upgrade"]()
        cache_index["upgrade"]()
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == "e1f2g3h4i5j6"

        push_tables["upgrade"]()
        assert (
            infer_alembic_revision(_InspectorProbe(inspect(conn)))
            == push_tables["revision"]
        )
        tables = set(inspect(conn).get_table_names())
        assert {
            "shared_db_pushchannelstate",
            "shared_db_pushbatch",
            "shared_db_pushqueueitem",
            "shared_db_pushqueuetarget",
            "shared_db_pushdeliveryrecord",
        }.issubset(tables)

        plan = runpy.run_path(str(revisions / "81bb625ba103_push_plans.py"))
        plan["upgrade"]()
        assert (
            infer_alembic_revision(_InspectorProbe(inspect(conn))) == plan["revision"]
        )
        plan["downgrade"]()
        assert (
            infer_alembic_revision(_InspectorProbe(inspect(conn)))
            == push_tables["revision"]
        )
        push_tables["downgrade"]()
        assert infer_alembic_revision(_InspectorProbe(inspect(conn))) == "e1f2g3h4i5j6"
        remaining = set(inspect(conn).get_table_names())
        assert "shared_db_pushqueueitem" not in remaining
    engine.dispose()
