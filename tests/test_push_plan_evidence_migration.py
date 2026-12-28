"""Upgrade populated dispatch databases without inventing historical evidence."""

from io import StringIO

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from test_alembic_upgrade import _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "3e7d01b5ac92"
_REVISION = "4bcf829e01d7"
_PLAN = "shared_db_pushplantarget"
_RECORD = "shared_db_pushdeliveryrecord"
_INDEX = "uq_pushdeliveryrecord_execution_key"


def _version(db):
    return db.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalar_one_or_none()


@pytest.mark.parametrize("draft", [False, True])
def test_evidence_keeps_data_from_develop_and_draft_and_repairs_missing_stamp(
    upgraded_dispatch_db, draft
):
    cfg, engine = upgraded_dispatch_db
    head = ScriptDirectory.from_config(cfg).get_current_head()
    if draft:
        command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(
            f"INSERT INTO {_PLAN} (batch_id,target_pk,epoch,start_part,approved_version,plan_fingerprint) "
            "VALUES (5,7,2,1,3,'old')"
        )
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushdispatchjob(batch_id,run_id,created_at,updated_at) "
            "VALUES (5,'legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushattempt "
            "(target_pk,batch_id,part_key,status,created_at,updated_at) "
            "VALUES (7,5,'body:0','sent',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushtargetclock(channel,target_type,target_id,last_sent_at) "
            "VALUES ('onebot','group','100',CURRENT_TIMESTAMP)"
        )
        # 历史上同批同消息可能留下多条记录，不能删改或随意选一条作为执行结论。
        for outcome in ("failed", "partial"):
            db.exec_driver_sql(
                f"INSERT INTO {_RECORD}(batch_id,queue_item_id,trigger_mode,action,outcome,platform,"
                "source_plugin,event_type,source_key,event_id,summary,targets_json,created_at) VALUES "
                "(5,3,'auto','push',?,'bilibili','dynamic_monitor','dynamic','1','2','legacy','[]',CURRENT_TIMESTAMP)",
                (outcome,),
            )
        if draft:
            db.exec_driver_sql(f"UPDATE {_PLAN} SET failure_recorded=1")
            db.exec_driver_sql(
                "UPDATE shared_db_pushdispatchjob SET auto_deadline_at='2026-10-01 01:02:03.123456'"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushcommand VALUES ('cmd','sig','{}',CURRENT_TIMESTAMP)"
            )
        original = {}
        for table in inspect(db).get_table_names():
            if table.startswith("shared_db_push"):
                result = db.exec_driver_sql(f"SELECT * FROM {table} ORDER BY 1")
                original[table] = (",".join(result.keys()), result.all())

    for _ in range(2):
        command.upgrade(cfg, "head")
        with engine.begin() as db:
            assert _version(db) == head
            for table, (fields, rows) in original.items():
                assert (
                    db.exec_driver_sql(f"SELECT {fields} FROM {table} ORDER BY 1").all()
                    == rows
                )
            assert db.exec_driver_sql(
                f"SELECT stop_reason, stopped_at, failure_reason, terminal_rejected FROM {_PLAN}"
            ).one() == (None, None, None, None)
            assert db.exec_driver_sql(f"SELECT execution_key FROM {_RECORD}").all() == [
                (None,),
                (None,),
            ]
            assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert db.exec_driver_sql("PRAGMA quick_check").scalar_one() == "ok"
            db.exec_driver_sql("DROP TABLE alembic_version")
        repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert _version(db) == head

    with engine.begin() as db:
        db.exec_driver_sql(f"UPDATE {_RECORD} SET execution_key='5:3' WHERE id=1")
        with pytest.raises(IntegrityError):
            db.exec_driver_sql(f"UPDATE {_RECORD} SET execution_key='5:3' WHERE id=2")


@pytest.mark.parametrize(
    "step", ["stop_reason", "stopped_at", "failure_reason", "execution_key", _INDEX]
)
@pytest.mark.parametrize("upgrade", [True, False])
def test_evidence_resumes_each_interrupted_ddl(upgraded_dispatch_db, step, upgrade):
    cfg, engine = upgraded_dispatch_db
    before, after = (_PREVIOUS, _REVISION) if upgrade else (_REVISION, _PREVIOUS)
    migrate = command.upgrade if upgrade else command.downgrade
    command.upgrade(cfg, before)

    def interrupt(db, cursor, stmt, *args):
        prefix = (
            ("CREATE UNIQUE INDEX", "DROP INDEX")
            if step == _INDEX
            else ("ALTER TABLE",)
        )
        if step in stmt and stmt.lstrip().startswith(prefix):
            raise RuntimeError("after ddl")

    event.listen(Engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="after ddl"):
            migrate(cfg, after)
    finally:
        event.remove(Engine, "after_cursor_execute", interrupt)
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _version(db) == before
    migrate(cfg, after)
    with engine.begin() as db:
        assert _version(db) == after
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _version(db) == after


def test_evidence_resumes_empty_stamp_with_partial_columns_and_values(
    upgraded_dispatch_db,
):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE {_PLAN} ADD COLUMN stopped_at DATETIME")
        db.exec_driver_sql(
            f"INSERT INTO {_PLAN} (batch_id,target_pk,epoch,start_part,approved_version,plan_fingerprint,stopped_at) "
            "VALUES (5,7,1,2,3,'old','2026-10-01 01:02:03.123456')"
        )
        db.exec_driver_sql("DELETE FROM alembic_version")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _version(db) == _PREVIOUS
    command.upgrade(cfg, "head")
    with engine.connect() as db:
        assert db.exec_driver_sql(
            f"SELECT stop_reason, stopped_at, failure_reason FROM {_PLAN}"
        ).one() == (None, "2026-10-01 01:02:03.123456", None)


@pytest.mark.parametrize(
    "ddl",
    [
        f"ALTER TABLE {_PLAN} ADD COLUMN stop_reason VARCHAR(32)",
        f"ALTER TABLE {_PLAN} ADD COLUMN stopped_at TIMESTAMP",
        f"ALTER TABLE {_PLAN} ADD COLUMN stopped_at DATETIME DEFAULT CURRENT_TIMESTAMP",
        f"ALTER TABLE {_PLAN} ADD COLUMN failure_reason TEXT AS (plan_fingerprint)",
        f"ALTER TABLE {_RECORD} ADD COLUMN execution_key VARCHAR(64) NOT NULL",
        f"CREATE UNIQUE INDEX {_INDEX} ON {_RECORD}(batch_id)",
        f"CREATE INDEX {_INDEX} ON {_RECORD}(execution_key)",
        f"CREATE UNIQUE INDEX {_INDEX} ON {_RECORD}(execution_key) WHERE action='push'",
    ],
)
def test_evidence_rejects_conflicts_before_modifying_schema_or_stamp(
    upgraded_dispatch_db, ddl
):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        if "(execution_key)" in ddl:
            db.exec_driver_sql(
                f"ALTER TABLE {_RECORD} ADD COLUMN execution_key VARCHAR(64)"
            )
        db.exec_driver_sql(ddl)
        before = db.exec_driver_sql("SELECT sql FROM sqlite_master ORDER BY name").all()
    with pytest.raises(RuntimeError, match=_REVISION):
        command.upgrade(cfg, _REVISION)
    with engine.begin() as db:
        assert _version(db) == _PREVIOUS
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=_REVISION):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _version(db) is None
        assert (
            db.exec_driver_sql("SELECT sql FROM sqlite_master ORDER BY name").all()
            == before
        )


@pytest.mark.parametrize(
    "url,sqltype",
    [("sqlite://", "DATETIME"), ("postgresql://", "TIMESTAMP WITH TIME ZONE")],
)
@pytest.mark.parametrize("name", ["", "secondary"])
def test_evidence_offline_ddl_only_on_default_bind(tmp_path, url, sqltype, name):
    cfg, _ = _config(tmp_path)
    cfg.set_main_option("sqlalchemy.url", url)
    (tmp_path / "alembic/env.py").write_text(
        f"""
from alembic import context
context.configure(url=context.config.get_main_option("sqlalchemy.url"))
with context.begin_transaction():
    context.run_migrations(name={name!r})
""",
        encoding="utf-8",
    )
    cfg.output_buffer = StringIO()
    command.upgrade(cfg, f"{_PREVIOUS}:{_REVISION}", sql=True)
    up = cfg.output_buffer.getvalue()
    cfg.output_buffer = StringIO()
    command.downgrade(cfg, f"{_REVISION}:{_PREVIOUS}", sql=True)
    down = cfg.output_buffer.getvalue()
    if name:
        assert _PLAN not in up + down and _RECORD not in up + down
        return
    assert "ADD COLUMN stop_reason VARCHAR(64)" in up
    assert f"ADD COLUMN stopped_at {sqltype}" in up
    assert "ADD COLUMN failure_reason TEXT" in up
    assert "ADD COLUMN execution_key VARCHAR(64)" in up
    assert f"CREATE UNIQUE INDEX {_INDEX}" in up
    assert down.index(f"DROP INDEX {_INDEX}") < down.index("DROP COLUMN execution_key")
    assert down.count("DROP COLUMN") == 4


@pytest.mark.parametrize(
    "conflict",
    [
        "DROP INDEX ix_pushattempt_batch_status",
        "ALTER TABLE shared_db_pushdispatchjob DROP COLUMN auto_deadline_at",
        "DROP TABLE shared_db_pushcommand",
        f"ALTER TABLE {_PLAN} DROP COLUMN failure_recorded",
    ],
)
def test_evidence_checks_draft_objects_before_any_ddl(upgraded_dispatch_db, conflict):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        assert _version(db) == _PREVIOUS
        db.exec_driver_sql(conflict)
    repair_alembic_version_if_needed(str(engine.url))
    with pytest.raises(RuntimeError, match=_PREVIOUS):
        command.upgrade(cfg, _REVISION)
    with engine.connect() as db:
        assert _version(db) == _PREVIOUS
        assert "stop_reason" not in {
            col["name"] for col in inspect(db).get_columns(_PLAN)
        }
