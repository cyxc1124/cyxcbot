"""Exercise revision 73f05d0a29e4 through the real Alembic runner."""

from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from test_alembic_upgrade import _ENV_PY, _config
from test_alembic_upgrade import upgraded_dispatch_db as upgraded_dispatch_db

from shared.db.alembic_repair import repair_alembic_version_if_needed

_PREVIOUS = "6cf18ad7e0f9"
_DEADLINE = "73f05d0a29e4"
_TABLE = "shared_db_pushdispatchjob"


@pytest.mark.parametrize("name", ["", "secondary"])
def test_deadline_only_runs_on_default_bind(tmp_path, name):
    cfg, path = _config(tmp_path)
    (tmp_path / "alembic/env.py").write_text(
        _ENV_PY.replace(
            "context.run_migrations()", f"context.run_migrations(name={name!r})"
        ),
        encoding="utf-8",
    )
    engine = create_engine(f"sqlite:///{path}")
    try:
        command.upgrade(cfg, _DEADLINE)
        assert inspect(engine).has_table(_TABLE) == (not name)
        if not name:
            assert "auto_deadline_at" in {
                c["name"] for c in inspect(engine).get_columns(_TABLE)
            }
        command.downgrade(cfg, _PREVIOUS)
        if not name:
            assert "auto_deadline_at" not in {
                c["name"] for c in inspect(engine).get_columns(_TABLE)
            }
    finally:
        engine.dispose()


_ASYNC_ENV = """
import asyncio
from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

def migrate(conn):
    context.configure(connection=conn, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()

async def run():
    engine = create_async_engine(context.config.get_main_option("sqlalchemy.url"))
    try:
        async with engine.connect() as conn:
            await conn.run_sync(migrate)
    finally:
        await engine.dispose()

asyncio.run(run())
"""


@pytest.mark.parametrize("use_async", [False, True])
def test_deadline_resumes_after_ddl_without_overwriting_revision(
    upgraded_dispatch_db, use_async
):
    cfg, engine = upgraded_dispatch_db
    if use_async:
        env = Path(cfg.get_main_option("script_location")) / "env.py"
        env.write_text(_ASYNC_ENV, encoding="utf-8")
        cfg.set_main_option(
            "sqlalchemy.url", str(engine.url.set(drivername="sqlite+aiosqlite"))
        )
    with engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushdispatchjob(batch_id,run_id,created_at,updated_at) "
            "VALUES (5,'legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )

    def interrupt(conn, cursor, stmt, params, ctx, many):
        if stmt.startswith("UPDATE alembic_version"):
            raise RuntimeError("before stamp")

    for migrate, before, after in (
        (command.upgrade, _PREVIOUS, _DEADLINE),
        (command.downgrade, _DEADLINE, _PREVIOUS),
    ):
        event.listen(Engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="before stamp"):
                migrate(cfg, after)
        finally:
            event.remove(Engine, "before_cursor_execute", interrupt)
        repair_alembic_version_if_needed(cfg.get_main_option("sqlalchemy.url"))
        with engine.connect() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                == before
            )
            names = {c["name"] for c in inspect(db).get_columns(_TABLE)}
            assert ("auto_deadline_at" in names) == (after == _DEADLINE)
        migrate(cfg, after)
        with engine.connect() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                == after
            )
            assert (
                db.exec_driver_sql(
                    "SELECT run_id FROM shared_db_pushdispatchjob"
                ).scalar_one()
                == "legacy"
            )


@pytest.mark.parametrize(
    "definition",
    [
        "TEXT",
        "TIMESTAMP",
        "DATETIME NOT NULL",
        "DATETIME DEFAULT CURRENT_TIMESTAMP",
        "DATETIME AS (created_at)",
    ],
)
def test_deadline_rejects_conflicting_column(upgraded_dispatch_db, definition):
    cfg, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql(
            f"ALTER TABLE {_TABLE} ADD COLUMN auto_deadline_at {definition}"
        )
    with pytest.raises(RuntimeError, match="auto_deadline_at"):
        command.upgrade(cfg, _DEADLINE)
    with engine.begin() as db:
        assert (
            db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == _PREVIOUS
        )
        db.exec_driver_sql("DELETE FROM alembic_version")
    with pytest.raises(RuntimeError, match="auto_deadline_at"):
        repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert not db.exec_driver_sql("SELECT version_num FROM alembic_version").first()


@pytest.mark.parametrize(
    "url,sqltype",
    [("sqlite://", "DATETIME"), ("postgresql://", "TIMESTAMP WITH TIME ZONE")],
)
@pytest.mark.parametrize("name", ["", "secondary"])
def test_deadline_offline_sql_for_both_directions(tmp_path, url, sqltype, name):
    from io import StringIO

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
            f"{_PREVIOUS}:{_DEADLINE}",
            f"ADD COLUMN auto_deadline_at {sqltype}",
        ),
        (command.downgrade, f"{_DEADLINE}:{_PREVIOUS}", "DROP COLUMN auto_deadline_at"),
    ):
        cfg.output_buffer = StringIO()
        migrate(cfg, versions, sql=True)
        sql = cfg.output_buffer.getvalue()
        assert (f"ALTER TABLE {_TABLE} {ddl}" in sql) == (not name)
        if name:
            assert _TABLE not in sql
