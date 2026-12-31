"""Rust redemption history must survive a retry between table DDL and stamp."""

from io import StringIO

import pytest
from alembic import command
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from test_alembic_upgrade import _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "bf23e378ab04"
_REVISION = "ab239f12c805"
_TABLE = "shared_db_rustshopredemption"
_VERSION = "SELECT version_num FROM alembic_version"


def test_redemption_migration_retries_without_losing_history(upgraded_dispatch_db):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO shared_db_rustplayerpoints(group_id,user_id,points) VALUES ('1','2',80)"
        )

    def interrupt(db, cursor, stmt, *args):
        if stmt.startswith("UPDATE alembic_version"):
            raise RuntimeError("before stamp")

    event.listen(Engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="before stamp"):
            command.upgrade(cfg, _REVISION)
    finally:
        event.remove(Engine, "before_cursor_execute", interrupt)

    repair_alembic_version_if_needed(str(engine.url))
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
        assert inspect(db).get_pk_constraint(_TABLE)["constrained_columns"] == [
            "bot_id",
            "group_id",
            "message_id",
        ]
        assert not inspect(db).get_foreign_keys(_TABLE)
        assert not db.exec_driver_sql(f"SELECT 1 FROM {_TABLE}").first()
        insert = (
            f"INSERT INTO {_TABLE} (bot_id, group_id, message_id, user_id, steam_id, "
            "binding_id, binding_alias, item_id, item_name, quantity, total_cost, "
            "remaining_points, status, created_at, updated_at) VALUES "
            "('3','1','4','2','123',5,'east','wood','木头',2,20,80,'attempted',"
            "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(insert)
        with pytest.raises(IntegrityError):
            db.exec_driver_sql(insert)

    command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
        assert db.exec_driver_sql(f"SELECT status,reason FROM {_TABLE}").one() == (
            "attempted",
            "",
        )
    command.downgrade(cfg, _PREVIOUS)
    with engine.connect() as db:
        assert not inspect(db).has_table(_TABLE)
        assert (
            db.exec_driver_sql(
                "SELECT points FROM shared_db_rustplayerpoints"
            ).scalar_one()
            == 80
        )


@pytest.mark.parametrize("malformed", ["missing_columns", "unexpected_unique"])
def test_redemption_rejects_incompatible_table(upgraded_dispatch_db, malformed):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    if malformed == "missing_columns":
        with engine.begin() as db:
            db.exec_driver_sql(f"CREATE TABLE {_TABLE} (message_id TEXT PRIMARY KEY)")
    else:
        command.upgrade(cfg, _REVISION)
        with engine.begin() as db:
            db.exec_driver_sql(
                f"CREATE UNIQUE INDEX one_message ON {_TABLE}(message_id)"
            )
            db.exec_driver_sql("UPDATE alembic_version SET version_num=?", (_PREVIOUS,))
    with pytest.raises(RuntimeError, match=_TABLE):
        command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=_TABLE):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert not db.exec_driver_sql(_VERSION).first()


@pytest.mark.parametrize("name", ["", "secondary"])
def test_redemption_postgres_offline_ddl_only_for_default_database(tmp_path, name):
    cfg, _ = _config(tmp_path)
    (tmp_path / "alembic/env.py").write_text(
        f"""
from alembic import context
context.configure(url="postgresql://")
with context.begin_transaction():
    context.run_migrations(name={name!r})
""",
        encoding="utf-8",
    )
    cfg.output_buffer = StringIO()
    command.upgrade(cfg, f"{_PREVIOUS}:{_REVISION}", sql=True)
    ddl = cfg.output_buffer.getvalue()
    if name:
        assert _TABLE not in ddl
    else:
        assert f"CREATE TABLE {_TABLE}" in ddl
        assert "PRIMARY KEY (bot_id, group_id, message_id)" in ddl
        assert ddl.count("TIMESTAMP WITH TIME ZONE") == 2
