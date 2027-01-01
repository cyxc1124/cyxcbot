"""Recover SQLite push queue DDL left behind before the Alembic stamp."""

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from test_alembic_upgrade import _config

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "e1f2g3h4i5j6"
_REVISION = "f2g3h4i5j6k7"
_CHANNEL = "shared_db_pushchannelstate"
_ITEM = "shared_db_pushqueueitem"
_RECORD = "shared_db_pushdeliveryrecord"
_INDEX = "ix_pushdeliveryrecord_mode_outcome_created"
_VERSION = "SELECT version_num FROM alembic_version"


@pytest.fixture
def queue_upgrade(tmp_path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{path}")
    try:
        yield cfg, engine
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "step,legacy_commit,empty",
    [
        (f"CREATE TABLE {_CHANNEL}", False, False),
        ("UPDATE alembic_version", False, False),
        (f"CREATE TABLE {_CHANNEL}", True, False),
        (f"CREATE TABLE {_ITEM}", True, True),
        (f"CREATE INDEX {_INDEX}", True, False),
    ],
)
def test_queue_upgrade_retries_after_interruption(
    queue_upgrade, step, legacy_commit, empty
):
    cfg, engine = queue_upgrade

    def interrupt(db, cursor, statement, *args):
        if statement.lstrip().startswith(step):
            if legacy_commit:
                # 模拟旧版 SQLite 已单独提交前几条 DDL。
                db.connection.driver_connection.commit()
            raise RuntimeError("interrupted")

    event.listen(Engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            command.upgrade(cfg, _REVISION)
    finally:
        event.remove(Engine, "after_cursor_execute", interrupt)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
        assert inspect(db).has_table(_CHANNEL) == legacy_commit
        if legacy_commit:
            db.exec_driver_sql(
                f"INSERT INTO {_CHANNEL}(channel,available,updated_at) VALUES ('onebot',1,CURRENT_TIMESTAMP)"
            )
        if empty:
            db.exec_driver_sql("DELETE FROM alembic_version")

    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
    command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
        assert len(inspect(db).get_indexes(_RECORD)) == 3
        if legacy_commit:
            assert db.exec_driver_sql(
                f"SELECT channel,available FROM {_CHANNEL}"
            ).one() == ("onebot", 1)
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
    command.upgrade(cfg, "head")


@pytest.mark.parametrize(
    "conflict",
    [
        f"ALTER TABLE {_RECORD} ADD COLUMN unexpected TEXT",
        f"CREATE UNIQUE INDEX wrong_unique ON {_RECORD}(source_key)",
        f"CREATE INDEX {_INDEX} ON {_RECORD}(outcome,trigger_mode,created_at)",
        f"CREATE INDEX {_INDEX} ON {_RECORD}(trigger_mode,outcome,created_at) WHERE batch_id IS NULL",
    ],
)
def test_queue_schema_conflict_blocks_all_changes(queue_upgrade, conflict):
    cfg, engine = queue_upgrade
    command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE alembic_version SET version_num=?", (_PREVIOUS,))
        db.exec_driver_sql("DROP INDEX ix_pushbatch_status_created")
        db.exec_driver_sql(f"DROP INDEX {_INDEX}")
        db.exec_driver_sql(conflict)

    with pytest.raises(RuntimeError, match=_REVISION):
        command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
        assert not inspect(db).get_indexes("shared_db_pushbatch")
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=_REVISION):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert not db.exec_driver_sql(_VERSION).first()
