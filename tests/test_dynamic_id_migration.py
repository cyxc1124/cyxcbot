"""Preserve dynamic cursors when moving from 32-bit databases to 64-bit IDs."""

from io import StringIO

import pytest
from alembic import command
from sqlalchemy import create_engine
from test_alembic_upgrade import _config

from shared.db.alembic_repair import repair_alembic_version_if_needed
from shared.db.dynamic_id_schema import TABLE

PREVIOUS = "16211a17a54e"
REVISION = "bf23e378ab04"


def test_sqlite_cursor_migration_does_not_rebuild_or_clear_state(tmp_path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, PREVIOUS)
    engine = create_engine(f"sqlite:///{path}")
    ids = (2**63 - 1, 718371505648435205)
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                f"INSERT INTO {TABLE} (uid,last_dynamic_id,initialized,pinned_dynamic_id,pending_deliveries,updated_at) "
                "VALUES ('100',?,1,?,'[]',CURRENT_TIMESTAMP)",
                ids,
            )
            db.exec_driver_sql(
                f"CREATE TRIGGER preserved AFTER UPDATE ON {TABLE} BEGIN SELECT 1; END"
            )
        version = "SELECT version_num FROM alembic_version"
        repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert db.exec_driver_sql(version).scalar_one() == PREVIOUS
        for migrate, target in (
            (command.upgrade, REVISION),
            (command.downgrade, PREVIOUS),
            (command.upgrade, REVISION),
        ):
            migrate(cfg, target)
            with engine.begin() as db:
                assert db.exec_driver_sql(version).scalar_one() == target
                assert (
                    db.exec_driver_sql(
                        f"SELECT last_dynamic_id,pinned_dynamic_id FROM {TABLE}"
                    ).one()
                    == ids
                )
                assert db.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name='preserved'"
                ).one() == ("preserved",)
        with engine.begin() as db:
            db.exec_driver_sql("DELETE FROM alembic_version")
        repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert db.exec_driver_sql(version).scalar_one() == REVISION
    finally:
        engine.dispose()


@pytest.mark.parametrize("url", ["postgresql://", "sqlite://"])
@pytest.mark.parametrize("name", ["", "secondary"])
def test_cursor_offline_ddl(tmp_path, url, name):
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
    for migrate, versions, sqltype in (
        (command.upgrade, f"{PREVIOUS}:{REVISION}", "BIGINT"),
        (command.downgrade, f"{REVISION}:{PREVIOUS}", "INTEGER"),
    ):
        cfg.output_buffer = StringIO()
        migrate(cfg, versions, sql=True)
        ddl = cfg.output_buffer.getvalue()
        if name or url == "sqlite://":
            assert TABLE not in ddl
        else:
            for column in ("last_dynamic_id", "pinned_dynamic_id"):
                assert (
                    f"ALTER TABLE {TABLE} ALTER COLUMN {column} TYPE {sqltype}" in ddl
                )
