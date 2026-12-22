"""A tab can retain a draft after the browser switches administrators."""

from urllib.parse import quote

from sqlalchemy import select
from test_push_admin_api import api_env as _api_env
from test_push_policy import GENERAL, PUSH, TIMEOUT

from admin.auth.jwt import create_access_token
from shared.db.models import PushCommand, User

api_env = _api_env
OPERATOR = "X-Cyxcbot-Expected-Admin"


async def test_admin_precondition_is_checked_before_any_command(api_env):
    env = api_env
    client = env["client"]
    headers = {**env["admin_headers"], OPERATOR: "previous"}
    cancel = PUSH + "/commands/cancel"
    body = {TIMEOUT: 90, "command_id": "pending"}
    for method, path, data in [
        ("GET", PUSH, None),
        ("PATCH", GENERAL, body),
        ("PATCH", PUSH, body),
        ("POST", cancel, body),
        ("POST", "/api/v1/push/batches/33/abort", {}),
        ("POST", "/api/v1/push/queue/release", {"items": [{"id": 11, "version": 1}]}),
        ("POST", "/api/v1/push/queue/ignore", {"items": [{"id": 11, "version": 1}]}),
    ]:
        res = await client.request(method, path, json=data, headers=headers)
        assert (
            res.status_code == 409 and res.headers.get("X-Cyxcbot-Admin-Changed") == "1"
        )
    async with env["dispatcher"].session() as db:
        assert not await db.scalar(select(PushCommand.command_key))
    current = await client.get(PUSH, headers=env["admin_headers"])
    assert current.json()[TIMEOUT] == 0
    res = await client.patch(PUSH, json=body, headers={**headers, OPERATOR: "admin"})
    assert res.status_code == 200 and res.json()["push_applied"]
    denied = await client.get(
        PUSH, headers={**env["viewer_headers"], OPERATOR: "admin"}
    )
    assert denied.status_code == 403


async def test_non_ascii_operator_and_duplicate_header(api_env):
    env = api_env
    name = "管理/员 +!"
    async with env["dispatcher"].session() as db, db.begin():
        pwd = await db.scalar(
            select(User.password_hash).where(User.username == "admin")
        )
        db.add(User(username=name, password_hash=pwd, is_admin=True))
    token = create_access_token(name, password_hash=pwd)
    headers = [("Authorization", f"Bearer {token}"), (OPERATOR, quote(name, safe="!"))]
    res = await env["client"].get(PUSH, headers=headers)
    assert res.status_code == 200
    res = await env["client"].get(PUSH, headers=headers + [(OPERATOR, "admin")])
    assert res.status_code == 409
