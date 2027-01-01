"""Corrupt stored credentials are operator errors, not a different login response."""

import asyncio
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from nonebot.log import logger
from test_auth_password_change import auth_client as auth_client

from admin.auth import password
from admin.schemas.common import ChangePasswordRequest


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.setattr(password, "_last_invalid_hash", OrderedDict())
    lines = []
    sink = logger.add(
        lines.append,
        level="DEBUG",
        filter=lambda record: record["file"].name == "password.py",
        diagnose=False,
    )
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert all(line.record["exception"] is None for line in lines)
    assert "private-" not in "".join(lines)


async def test_login_only_reports_invalid_stored_format(auth_client, reports):
    from shared.db.models import User

    client, factory = auth_client
    async with factory.begin() as session:
        user = User(username="private-user", password_hash="private-malformed")
        session.add(user)
        await session.flush()
        user_id = user.id

    for name in ("admin", "private-unknown", "private-user", "private-user"):
        response = await client.post(
            "auth/login", json={"username": name, "password": "private-wrong"}
        )
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid credentials"}
        if name != "private-user":
            assert not reports

    (report,) = reports
    assert report.record["level"].name == "ERROR"
    assert "校验数据格式异常" in report and f"用户 ID {user_id}" in report


async def test_non_text_storage_rejects_login_and_existing_session(
    auth_client, reports
):
    from sqlalchemy import select
    from test_auth_password_change import NEW_PASSWORD, OLD_PASSWORD

    from shared.db.models import User

    client, factory = auth_client
    assert (await client.get("auth/me")).status_code == 200
    async with factory.begin() as session:
        user = await session.scalar(select(User).where(User.username == "admin"))
        original = user.password_hash
        user_id = user.id
        # A BLOB containing the original bytes must still be rejected.
        user.password_hash = original.encode("utf-8")

    login = {"username": "admin", "password": OLD_PASSWORD}
    response = await client.post("auth/login", json=login)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    change = {"current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD}
    response = await client.put("auth/password", json=change)
    assert response.status_code == 401
    assert response.json() == {"detail": "Password changed, please log in again"}
    assert (await client.get("auth/me")).status_code == 401
    (report,) = reports
    assert f"用户 ID {user_id}" in report
    assert (
        original not in report
        and OLD_PASSWORD not in report
        and NEW_PASSWORD not in report
    )

    async with factory.begin() as session:
        user = await session.get(User, user_id)
        assert user.password_hash == original.encode("utf-8")
        user.password_hash = original
    assert (await client.post("auth/login", json=login)).status_code == 200
    assert (await client.put("auth/password", json=change)).status_code == 200
    assert len(reports) == 1


@pytest.mark.parametrize("stored", ["private-malformed", b"private-bytes", None])
async def test_change_password_keeps_current_error_and_shares_limit(
    auth_client, reports, monkeypatch, stored
):
    from admin.api.v1 import auth

    now = 0.0
    monkeypatch.setattr(password, "monotonic", lambda: now)
    user = SimpleNamespace(id=123, password_hash=stored)
    body = ChangePasswordRequest(
        current_password="private-current", new_password="private-new"
    )
    with pytest.raises(HTTPException) as failure:
        await auth.change_password(body, user, None)
    assert failure.value.status_code == 400 and failure.value.detail == "当前密码不正确"
    assert len(reports) == 1
    now = 59
    assert not password.verify_password(
        body.current_password, user.password_hash, user_id=123
    )
    assert len(reports) == 1
    assert not password.verify_password(
        body.current_password, user.password_hash, user_id=124
    )
    assert len(reports) == 2
    now = 60
    checks = await asyncio.gather(
        *(
            asyncio.to_thread(
                password.verify_password,
                body.current_password,
                user.password_hash,
                user_id=123,
            )
            for _ in range(8)
        )
    )
    assert not any(checks)
    assert len(reports) == 3 and "用户 ID 123" in reports[-1]


def test_unsupported_input_and_non_account_checks_are_quiet(reports):
    assert not password.verify_password(
        "private-\ud800", "private-malformed", user_id=1
    )
    assert not password.verify_password("private-wrong", "private-malformed")
    assert not reports
