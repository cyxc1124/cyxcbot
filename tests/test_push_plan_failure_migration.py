"""Keep existing plans intact when adding per-approval failure evidence."""

from io import StringIO

import pytest
from alembic import command
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from test_alembic_upgrade import _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_TABLE = "shared_db_pushplantarget"
pytestmark = pytest.mark.parametrize(
    "previous,revision,column",
    [
        ("7a941ec40f63", "3e7d01b5ac92", "failure_recorded"),
        ("4bcf829e01d7", "16211a17a54e", "terminal_rejected"),
    ],
)


def _version(db):
    return db.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalar_one_or_none()


def test_plan_failure_migration_resumes_and_repairs(
    upgraded_dispatch_db, previous, revision, column
):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, previous)
    with engine.begin() as db:
        db.exec_driver_sql(
            f"INSERT INTO {_TABLE} (batch_id,target_pk,epoch,start_part,approved_version,plan_fingerprint) "
            "VALUES (5,7,1,2,3,'old')"
        )

    def interrupt(db, cursor, stmt, *args):
        if stmt.startswith("UPDATE alembic_version"):
            raise RuntimeError("before stamp")

    for migrate, before, after in (
        (command.upgrade, previous, revision),
        (command.downgrade, revision, previous),
    ):
        event.listen(Engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="before stamp"):
                migrate(cfg, after)
        finally:
            event.remove(Engine, "before_cursor_execute", interrupt)
        repair_alembic_version_if_needed(str(engine.url))
        with engine.begin() as db:
            assert _version(db) == before
            columns = {c["name"] for c in inspect(db).get_columns(_TABLE)}
            assert (column in columns) == (after == revision)
            if after == revision:
                assert (
                    db.exec_driver_sql(f"SELECT {column} FROM {_TABLE}").scalar_one()
                    is None
                )
                db.exec_driver_sql(f"UPDATE {_TABLE} SET {column}=1")
        migrate(cfg, after)
        with engine.begin() as db:
            assert _version(db) == after
            assert db.exec_driver_sql(
                f"SELECT batch_id,target_pk,start_part FROM {_TABLE}"
            ).one() == (5, 7, 2)
            if after == revision:
                assert (
                    db.exec_driver_sql(f"SELECT {column} FROM {_TABLE}").scalar_one()
                    == 1
                )
            db.exec_driver_sql("DELETE FROM alembic_version")
        repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert _version(db) == after


@pytest.mark.parametrize(
    "definition",
    ["TEXT", "BOOLEAN NOT NULL", "BOOLEAN DEFAULT 0", "BOOLEAN AS (epoch > 0)"],
)
def test_plan_failure_migration_rejects_incompatible_column(
    upgraded_dispatch_db, definition, previous, revision, column
):
    cfg, engine = upgraded_dispatch_db
    command.upgrade(cfg, previous)
    with engine.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE {_TABLE} ADD COLUMN {column} {definition}")
    with pytest.raises(RuntimeError, match=column):
        command.upgrade(cfg, revision)
    with engine.begin() as db:
        assert _version(db) == previous
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match=column):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert _version(db) is None


@pytest.mark.parametrize("url", ["sqlite://", "postgresql://"])
@pytest.mark.parametrize("name", ["", "secondary"])
def test_plan_failure_offline_ddl_on_primary_only(
    tmp_path, url, name, previous, revision, column
):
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
    for migrate, versions, ddl in (
        (
            command.upgrade,
            f"{previous}:{revision}",
            f"ADD COLUMN {column} BOOLEAN",
        ),
        (command.downgrade, f"{revision}:{previous}", f"DROP COLUMN {column}"),
    ):
        cfg.output_buffer = StringIO()
        migrate(cfg, versions, sql=True)
        assert (f"ALTER TABLE {_TABLE} {ddl}" in cfg.output_buffer.getvalue()) == (
            not name
        )
