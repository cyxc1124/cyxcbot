"""Resume revision 6cf18ad7e0f9 after individual SQLite DDL commits."""

import pytest
from alembic import command
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "c8b41d3a070e"
_DISPATCH = "6cf18ad7e0f9"
_JOB = "shared_db_pushdispatchjob"
_ATTEMPT = "shared_db_pushattempt"
_DECISION = "shared_db_pushdecision"
_INDEXES = {
    "ix_pushdispatchjob_phase_run_batch",
    "ix_pushdispatchjob_phase_expires",
    "ix_pushattempt_target_part_id",
    "ix_pushattempt_batch_status",
}


def _revision(db):
    return db.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalar_one_or_none()


@pytest.mark.parametrize(
    "step", [_JOB, _ATTEMPT, _DECISION, *sorted(_INDEXES), "stamp"]
)
def test_dispatch_resumes_after_each_ddl_and_backfill(upgraded_dispatch_db, step):
    cfg, engine = upgraded_dispatch_db
    command.downgrade(cfg, _PREVIOUS)
    with engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE shared_db_pushqueuetarget SET status='sent', subscription_id='abc'"
        )

    def interrupt(conn, cursor, statement, *args):
        if statement.lstrip().startswith(
            (f"CREATE TABLE {step} ", f"CREATE INDEX {step} ")
        ):
            raise RuntimeError("after ddl")
        if step == "stamp" and statement.startswith("UPDATE alembic_version"):
            raise RuntimeError("before stamp")

    hook = "before_cursor_execute" if step == "stamp" else "after_cursor_execute"
    event.listen(Engine, hook, interrupt)
    try:
        with pytest.raises(RuntimeError, match="after ddl|before stamp"):
            command.upgrade(cfg, _DISPATCH)
    finally:
        event.remove(Engine, hook, interrupt)
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _revision(db) == _DISPATCH
    command.upgrade(cfg, "head")
    with engine.connect() as db:
        assert {
            index["name"]
            for table in (_JOB, _ATTEMPT)
            for index in inspect(db).get_indexes(table)
        } == _INDEXES
        assert not db.exec_driver_sql(f"SELECT * FROM {_JOB}").first()
        assert not db.exec_driver_sql(f"SELECT * FROM {_ATTEMPT}").first()
        assert db.exec_driver_sql(
            f"SELECT event_key,target_key,subscription_id,decision FROM {_DECISION}"
        ).all() == [("bilibili:dynamic:1:2", "group:100", "abc", "sent")]


@pytest.mark.parametrize(
    "empty, missing_index", [(False, True), (True, True), (True, False)]
)
def test_dispatch_resume_keeps_existing_rows_and_restores_missing_decisions(
    upgraded_dispatch_db, empty, missing_index
):
    cfg, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE shared_db_pushqueueitem SET status='ignored'")
        db.exec_driver_sql("UPDATE shared_db_pushqueuetarget SET status='sent'")
        db.exec_driver_sql(
            f"INSERT INTO {_JOB}(batch_id,run_id,created_at,updated_at) "
            "VALUES (5,'legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            f"INSERT INTO {_ATTEMPT}(id,target_pk,batch_id,part_key,status,created_at,updated_at) "
            "VALUES (13,7,5,'body:1','sent',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            f"INSERT INTO {_DECISION}(id,event_key,target_key,decision,created_at) "
            "VALUES (17,'bilibili:dynamic:1:2','group:100','sent','2021-01-01')"
        )
        if missing_index:
            db.exec_driver_sql("DROP INDEX ix_pushattempt_batch_status")
        db.exec_driver_sql(
            "DELETE FROM alembic_version"
            if empty
            else f"UPDATE alembic_version SET version_num='{_PREVIOUS}'"
        )
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _revision(db) == _DISPATCH
    command.upgrade(cfg, _DISPATCH)
    with engine.connect() as db:
        assert _revision(db) == _DISPATCH
        assert db.exec_driver_sql(f"SELECT batch_id,run_id FROM {_JOB}").all() == [
            (5, "legacy")
        ]
        assert db.exec_driver_sql(
            f"SELECT id,target_pk,status FROM {_ATTEMPT}"
        ).all() == [(13, 7, "sent")]
        assert db.exec_driver_sql(
            f"SELECT id,created_at FROM {_DECISION} WHERE decision='sent'"
        ).all() == [(17, "2021-01-01")]
        assert db.exec_driver_sql(
            f"SELECT target_key FROM {_DECISION} WHERE decision='ignored'"
        ).all() == [("*",)]


@pytest.mark.parametrize(
    "conflict",
    [
        f"ALTER TABLE {_JOB} RENAME COLUMN phase TO old_phase",
        f"ALTER TABLE {_ATTEMPT} ADD COLUMN unexpected TEXT",
        f"CREATE UNIQUE INDEX unexpected_unique ON {_DECISION}(event_key)",
        f"CREATE INDEX ix_pushattempt_batch_status ON {_ATTEMPT}(status,batch_id)",
        f"CREATE INDEX ix_pushattempt_batch_status ON {_ATTEMPT}(batch_id,status) WHERE status='sent'",
    ],
)
def test_dispatch_conflict_prevents_any_ddl_or_stamp(upgraded_dispatch_db, conflict):
    _, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql(f"UPDATE alembic_version SET version_num='{_PREVIOUS}'")
        db.exec_driver_sql(
            f"INSERT INTO {_JOB}(batch_id,run_id,created_at,updated_at) VALUES (5,'original',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql("DROP INDEX ix_pushdispatchjob_phase_expires")
        db.exec_driver_sql("DROP INDEX ix_pushattempt_batch_status")
        db.exec_driver_sql(conflict)
    with pytest.raises(RuntimeError, match="6cf18ad7e0f9"):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.begin() as db:
        assert _revision(db) == _PREVIOUS
        assert (
            db.exec_driver_sql(f"SELECT run_id FROM {_JOB}").scalar_one() == "original"
        )
        assert "ix_pushdispatchjob_phase_expires" not in {
            i["name"] for i in inspect(db).get_indexes(_JOB)
        }
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match="6cf18ad7e0f9"):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _revision(db) is None


def test_dispatch_repair_leaves_clean_predecessor_and_unknown_revision_alone(
    upgraded_dispatch_db,
):
    cfg, engine = upgraded_dispatch_db
    command.downgrade(cfg, _PREVIOUS)
    repair_alembic_version_if_needed(str(engine.url))
    with engine.begin() as db:
        assert _revision(db) == _PREVIOUS
        assert not inspect(db).has_table(_JOB)
    command.upgrade(cfg, _DISPATCH)
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE alembic_version SET version_num='other'")
        db.exec_driver_sql("DROP INDEX ix_pushattempt_batch_status")
    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _revision(db) == "other"
        assert "ix_pushattempt_batch_status" not in {
            i["name"] for i in inspect(db).get_indexes(_ATTEMPT)
        }


def test_dispatch_repair_retries_after_failed_backfill(upgraded_dispatch_db):
    cfg, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql(f"UPDATE alembic_version SET version_num='{_PREVIOUS}'")
        db.exec_driver_sql("UPDATE shared_db_pushqueuetarget SET status='sent'")

    def interrupt(db, cursor, statement, *args):
        if statement.startswith(f"INSERT INTO {_DECISION}"):
            raise RuntimeError("during backfill")

    event.listen(Engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="during backfill"):
            repair_alembic_version_if_needed(str(engine.url))
    finally:
        event.remove(Engine, "after_cursor_execute", interrupt)
    with engine.connect() as db:
        assert _revision(db) == _PREVIOUS
        assert not db.exec_driver_sql(f"SELECT 1 FROM {_DECISION}").first()
    repair_alembic_version_if_needed(str(engine.url))
    command.upgrade(cfg, "head")
    with engine.connect() as db:
        assert db.exec_driver_sql(f"SELECT decision FROM {_DECISION}").all() == [
            ("sent",)
        ]


@pytest.mark.parametrize(
    "conflict",
    [
        f"ALTER TABLE {_JOB} ADD COLUMN auto_deadline_at DATETIME",
        "ALTER TABLE shared_db_pushplantarget ADD COLUMN failure_recorded BOOLEAN",
        f"DROP TABLE {_ATTEMPT}",
    ],
)
def test_dispatch_repair_rejects_impossible_ddl_order(upgraded_dispatch_db, conflict):
    _, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql(f"UPDATE alembic_version SET version_num='{_PREVIOUS}'")
        db.exec_driver_sql(conflict)
        db.exec_driver_sql("DROP INDEX ix_pushdispatchjob_phase_expires")
    with pytest.raises(RuntimeError, match=_DISPATCH):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _revision(db) == _PREVIOUS
        assert "ix_pushdispatchjob_phase_expires" not in {
            i["name"] for i in inspect(db).get_indexes(_JOB)
        }
