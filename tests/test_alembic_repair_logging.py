"""Report the inferred revision only after startup repair commits."""

from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from shared.db import alembic_repair as repair


@pytest.mark.parametrize("asynchronous", [True, False])
@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize("dispatch", [True, False])
def test_repair_logs_only_committed_changes(
    monkeypatch, asynchronous, commit, dispatch
):
    url = "sqlite+aiosqlite:///:memory:" if asynchronous else "sqlite:///:memory:"
    monkeypatch.setattr(repair, "_sqlite_file_missing", lambda _: False)
    monkeypatch.setattr(
        repair, "repair_url_candidates", lambda _: [(url, asynchronous)]
    )
    resume = Mock()
    monkeypatch.setattr(repair, "_resume_dispatch", resume)
    messages = []
    commits = []

    def setup(conn):
        conn.exec_driver_sql("CREATE TABLE shared_db_user (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE alembic_version (version_num TEXT PRIMARY KEY)"
        )
        if dispatch:
            conn.exec_driver_sql(f"CREATE TABLE {repair.JOB} (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO alembic_version VALUES ('c8b41d3a070e')")

        @event.listens_for(conn, "commit")
        def before_commit(_):
            commits.append(len(messages))
            if not commit:
                raise SQLAlchemyError("private-commit-marker")

    sink = repair.logger.add(
        lambda line: messages.append(line.record["message"]),
        level="WARNING",
        filter=lambda record: record["file"].path == repair.__file__,
    )
    try:
        repair.repair_alembic_version_if_needed(url, before_repair=setup)
    finally:
        repair.logger.remove(sink)

    assert commits == [0]
    assert resume.call_count == int(dispatch)
    (message,) = messages
    if commit:
        expected = "已补齐 SQLite" if dispatch else "已标记为 a1b2c3d4e5f6"
        assert expected in message
    else:
        assert "跳过自动标记" in message
        assert "已标记为" not in message and "已补齐" not in message
        assert "private-commit-marker" not in message
