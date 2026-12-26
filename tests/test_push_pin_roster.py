"""Split observations must preserve the original audience and their decisions."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_admin_api import _claim_request, _target_revision
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _onebot, _selection

from admin.api.v1 import targets
from shared.db.defaults import utcnow
from shared.push import PlannedTarget
from shared.push.subscriptions import capture_subscriptions

A, B, C = "10001", "10002", "10003"
URL = "/api/v1/dynamic-targets"


@pytest.mark.parametrize(
    "case",
    [
        "replaced",
        "replaced_cleanup",
        "retired",
        "retired_new_body",
        "retired_cleanup",
        "joined_during_fetch",
        "joined_during_fetch_cleanup",
    ],
)
@pytest.mark.parametrize("kind", ["pinned", "dynamic"])
async def test_split_pin_continuous_audience(api_env, monkeypatch, case, kind):
    dispatcher = api_env["dispatcher"]
    monkeypatch.setattr(targets, "get_session", dispatcher.session)
    client, headers = api_env["client"], api_env["admin_headers"]
    response = await client.post(
        URL, headers=headers, json={"uid": "100", "name": "test", "group_ids": [A, B]}
    )
    assert response.status_code == 201
    mapping = response.json()

    async def change(groups):
        nonlocal mapping
        result = await client.patch(
            f"{URL}/{mapping['id']}",
            headers=headers,
            params=_target_revision(mapping),
            json={"group_ids": groups},
        )
        assert result.status_code == 200
        mapping = result.json()

    async def stage(request, *, first=False):
        async with dispatcher.session() as db, db.begin():
            return await dispatcher.stage_event(
                request,
                session=db,
                auto_targets=set() if first else {("group", B)},
                reopen_terminal=first and kind == "pinned",
            )

    async def scope():
        return await capture_subscriptions("dynamic_monitor", "100", [A, B, C], [])

    async def approve(item_id):
        row = await _api(api_env, f"queue/{item_id}")
        receipt = await _api(
            api_env,
            "queue/release",
            {"items": [_selection(row)], "command_id": f"pin_{item_id}"},
        )
        await dispatcher.wait_for_batch(receipt["batch"]["id"])

    posts = []

    async def send(*, group_id, message):
        posts.append(str(group_id))
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    captured = await scope()
    replaced = case.startswith("replaced")
    joined = case.startswith("joined")
    if joined:
        await change([A, B, C])
    if replaced:
        await change([A])
        await change([A, B])
    request = replace(
        _claim_request(A),
        event_type=kind,
        event_time=None,
        event_time_reliable=False,
        observed_at=utcnow(),
        subscription_scope=captured,
    )
    first = await stage(request, first=True)
    if not replaced and not joined:
        await change([B])
        item = await dispatcher.store.get_item(first.item_id)
        assert item.recipients_retired
    if case in ("replaced_cleanup", "joined_during_fetch_cleanup"):
        await approve(first.item_id)
    if case.endswith("cleanup"):
        await dispatcher.store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
        await dispatcher.store.recover_interrupted_items()
    current = await scope()
    assert (current[f"group:{B}"] != captured[f"group:{B}"]) == replaced
    late = replace(
        request,
        event_type="video" if kind == "dynamic" else kind,
        targets=[
            PlannedTarget("group", group) for group in ((B, C) if joined else (B,))
        ],
        observed_at=utcnow(),
        subscription_scope=current,
        payload={"updated": True} if case == "retired_new_body" else request.payload,
    )
    result = await stage(late)
    assert result.batch_id is None
    pending = (await _api(api_env, "queue"))["items"]
    for row in pending:
        await approve(row["id"])
    assert sorted(posts) == ([A] if replaced else [A, B] if joined else [B])
    assert await dispatcher.store.recover_interrupted_items() == (0, 0)
