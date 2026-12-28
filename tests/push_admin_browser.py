"""Run explicitly after building web/. Serve the bundle and API through local ASGI."""

import asyncio
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as api_env

from admin.api.v1 import setup
from admin.auth.jwt import create_access_token
from shared.db.models import User


@pytest.mark.parametrize("list_fails", [False, True])
async def test_late_release_after_another_admin_stopped_batch(
    api_env, monkeypatch, list_fails
):
    assert Path("web/dist/index.html").is_file(), "Build web/ first"
    client, dispatcher = api_env["client"], api_env["dispatcher"]
    monkeypatch.setattr(setup, "get_session", dispatcher.session)
    entered, resume, accepted, deliver = (asyncio.Event() for _ in range(4))
    failed_reads = asyncio.Event()
    posts = []
    batch_id = None

    class Handler(_SimpleHandler):
        async def prepare_message(self, item, *, at_all):
            entered.set()
            await resume.wait()
            return await super().prepare_message(item, at_all=at_all)

    handler = Handler({"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    await dispatcher.store.enqueue(_claim_request("10001"))
    password_hash = secrets.token_hex(32)
    async with dispatcher.session() as db, db.begin():
        db.add(User(username="other", password_hash=password_hash, is_admin=True))
    token = create_access_token("other", password_hash=password_hash)

    async def serve(route):
        nonlocal batch_id
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "push.test":
            return await route.abort()
        if url.path == "/api/v1/connections/bots":
            return await route.fulfill(
                json={
                    "qq": {"connected": True, "bot_count": 1, "bots": []},
                    "official_qq": {"connected": False, "configured": False},
                }
            )
        if url.path.startswith("/api/") and not (
            url.path.startswith("/api/v1/push/")
            or url.path in {"/api/v1/setup/status", "/api/v1/auth/me"}
        ):
            return await route.fulfill(json={})
        if url.path == "/api/v1/push/batches" and deliver.is_set() and list_fails:
            failed_reads.set()
            return await route.fulfill(status=503, json={})
        headers = api_env["admin_headers"].copy()
        if url.path.startswith("/api/v1/push/"):
            headers["X-Cyxcbot-Expected-Admin"] = req.headers[
                "x-cyxcbot-expected-admin"
            ]
        if req.method == "POST":
            posts.append(url.path)
        response = await client.request(
            req.method,
            url.path + ("?" + url.query if url.query else ""),
            headers=headers,
            json=req.post_data_json if req.post_data else None,
        )
        if url.path == "/api/v1/push/queue/release":
            batch_id = response.json()["batch"]["id"]
            accepted.set()
            await deliver.wait()
        await route.fulfill(
            status=response.status_code,
            body=response.content,
            content_type=response.headers.get("content-type"),
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium")
        try:
            page = await browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(7000)
            await page.route("**/*", serve)
            await page.goto("http://push.test/push/queue")
            await page.get_by_role("button", name="放行", exact=True).click()
            await page.get_by_role("button", name="确认放行", exact=True).click()
            async with asyncio.timeout(5):
                await accepted.wait()
                await entered.wait()
                abort = await client.post(
                    f"/api/v1/push/batches/{batch_id}/abort",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert abort.status_code == 202
                resume.set()
                await dispatcher.wait_for_batch(batch_id)
            await page.get_by_role("button", name="返回列表").click()
            await page.get_by_role("button", name="查看 1 个目标明细").click()
            await expect(page.locator("article")).to_contain_text("已中止")
            deliver.set()
            await expect(
                page.get_by_text(f"放行批次 #{batch_id} 已中止")
            ).to_be_visible()
            if list_fails:
                await asyncio.wait_for(failed_reads.wait(), 5)
                await expect(
                    page.get_by_text("运行批次列表不完整", exact=False)
                ).to_be_visible()
            await expect(page.get_by_role("button", name="中止批次")).to_have_count(0)
            assert posts == ["/api/v1/push/queue/release"]
            assert not handler.sent and await dispatcher.store.count_pending() == 1
        finally:
            resume.set()
            deliver.set()
            await browser.close()
            assert not errors
