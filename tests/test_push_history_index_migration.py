"""Queue cleanup index upgrades preserve historical and duplicate audit rows."""

from io import StringIO

import pytest
from alembic import command
from sqlalchemy import inspect
from test_alembic_upgrade import _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "ab239f12c805"
_REVISION = "718c49e6f23d"
_TABLE = "shared_db_pushdeliveryrecord"
_INDEX = "ix_pushdeliveryrecord_item_batch"
_VERSION = "SELECT version_num FROM alembic_version"


def test_history_index_preserves_audits_and_recovers_stamp(upgraded_dispatch_db):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(
            f"INSERT INTO {_TABLE}(queue_item_id,batch_id,trigger_mode,action,outcome,"
            "platform,source_plugin,event_type,source_key,event_id,summary,targets_json,created_at) "
            "VALUES (3,5,'auto','push',?,'bilibili','dynamic_monitor','dynamic','1','2',"
            "'legacy','[]',CURRENT_TIMESTAMP)",
            [("failed",), ("partial",)],
        )
    command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        indexes = {i["name"]: i for i in inspect(db).get_indexes(_TABLE)}
        assert indexes[_INDEX]["column_names"] == ["queue_item_id", "batch_id"]
        assert not indexes[_INDEX]["unique"]
        # SQLite may have committed CREATE INDEX before the version update.
        db.exec_driver_sql("UPDATE alembic_version SET version_num=?", (_PREVIOUS,))
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
    command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _REVISION
    command.downgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        assert _INDEX not in {i["name"] for i in inspect(db).get_indexes(_TABLE)}
        assert db.exec_driver_sql(
            f"SELECT queue_item_id,batch_id,outcome FROM {_TABLE} ORDER BY id"
        ).all() == [(3, 5, "failed"), (3, 5, "partial")]
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS


@pytest.mark.parametrize(
    "definition",
    [
        f"INDEX {_INDEX} ON {_TABLE}(batch_id,queue_item_id)",
        f"UNIQUE INDEX {_INDEX} ON {_TABLE}(queue_item_id,batch_id)",
        f"INDEX {_INDEX} ON {_TABLE}(queue_item_id,batch_id) WHERE batch_id IS NULL",
    ],
)
def test_history_index_rejects_conflicting_definition(upgraded_dispatch_db, definition):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(f"CREATE {definition}")
    with pytest.raises(RuntimeError, match=_INDEX):
        command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert db.exec_driver_sql(_VERSION).scalar_one() == _PREVIOUS
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=_INDEX):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert not db.exec_driver_sql(_VERSION).first()


@pytest.mark.parametrize("name", ["", "secondary"])
def test_history_index_postgres_offline_ddl(tmp_path, name):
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
    command.downgrade(cfg, f"{_REVISION}:{_PREVIOUS}", sql=True)
    ddl = cfg.output_buffer.getvalue()
    if name:
        assert _INDEX not in ddl
    else:
        assert f"CREATE INDEX {_INDEX} ON {_TABLE} (queue_item_id, batch_id)" in ddl
        assert f"DROP INDEX {_INDEX}" in ddl
