"""The command journal upgrades once and tolerates interrupted SQLite DDL."""

from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from test_alembic_upgrade import _ENV_PY, _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import (
    _InspectorProbe,
    infer_alembic_revision,
    repair_alembic_version_if_needed,
)

_PREVIOUS = "73f05d0a29e4"
_REVISION = "7a941ec40f63"
_TABLE = "shared_db_pushcommand"


@pytest.mark.parametrize("name", ["", "secondary"])
def test_command_migration_primary_bind_only(tmp_path: Path, name):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, _PREVIOUS)
    (tmp_path / "alembic/env.py").write_text(
        _ENV_PY.replace("run_migrations()", f"run_migrations(name={name!r})")
    )
    engine = create_engine(f"sqlite:///{path}")
    try:
        command.upgrade(cfg, _REVISION)
        assert inspect(engine).has_table(_TABLE) == (name == "")
        command.downgrade(cfg, _PREVIOUS)
        assert not inspect(engine).has_table(_TABLE)
    finally:
        engine.dispose()


def test_command_migration_crash_before_stamp_and_empty_revision(tmp_path: Path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, _PREVIOUS)

    def interrupt(db, cursor, stmt, *args):
        if stmt.startswith("UPDATE alembic_version"):
            raise RuntimeError("interruption before stamp")

    event.listen(Engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interruption"):
            command.upgrade(cfg, _REVISION)
    finally:
        event.remove(Engine, "before_cursor_execute", interrupt)
    engine = create_engine(f"sqlite:///{path}")
    try:
        repair_alembic_version_if_needed(str(engine.url))
        with engine.begin() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                == _PREVIOUS
            )
            assert infer_alembic_revision(_InspectorProbe(inspect(db))) == _REVISION
            db.exec_driver_sql(
                f"CREATE INDEX by_signature ON {_TABLE}(request_signature)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushcommand VALUES ('key','signature','{}',CURRENT_TIMESTAMP)"
            )
        command.upgrade(cfg, _REVISION)
        with engine.begin() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT result FROM shared_db_pushcommand"
                ).scalar_one()
                == "{}"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushcommand VALUES ('other','signature','{}',CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql("DELETE FROM alembic_version")
        repair_alembic_version_if_needed(str(engine.url))
        with engine.begin() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                == _REVISION
            )
        command.downgrade(cfg, _PREVIOUS)
        with engine.begin() as db:
            assert not inspect(db).has_table(_TABLE)
            db.exec_driver_sql(
                "CREATE TABLE shared_db_pushcommand (command_key TEXT PRIMARY KEY, "
                "request_signature VARCHAR(64) NOT NULL, result JSON NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        with pytest.raises(RuntimeError, match="现有结构"):
            command.upgrade(cfg, _REVISION)
        with engine.begin() as db:
            db.exec_driver_sql("DELETE FROM alembic_version")
        with pytest.raises(RuntimeError, match="现有结构"):
            repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert not db.exec_driver_sql(
                "SELECT version_num FROM alembic_version"
            ).first()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "index",
    [
        None,
        "(request_signature)",
        "(lower(request_signature)) WHERE result IS NOT NULL",
    ],
)
def test_command_rejects_extra_uniqueness_without_stamping(upgraded_dispatch_db, index):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        inline = " UNIQUE" if index is None else ""
        db.exec_driver_sql(
            f"CREATE TABLE {_TABLE} (command_key VARCHAR(64) NOT NULL PRIMARY KEY, "
            f"request_signature VARCHAR(64) NOT NULL{inline}, result JSON NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        if index:
            db.exec_driver_sql(f"CREATE UNIQUE INDEX by_signature ON {_TABLE}{index}")
        db.exec_driver_sql(
            f"INSERT INTO {_TABLE} VALUES ('key','signature','{{}}',CURRENT_TIMESTAMP)"
        )
    repair_alembic_version_if_needed(str(engine.url))
    with pytest.raises(RuntimeError, match=_TABLE):
        command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert (
            db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == _PREVIOUS
        )
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=_TABLE):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert not db.exec_driver_sql("SELECT version_num FROM alembic_version").first()
        assert (
            db.exec_driver_sql(f"SELECT command_key FROM {_TABLE}").scalar_one()
            == "key"
        )
