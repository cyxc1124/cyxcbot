"""Explicit browser check for the Bilibili queue. Build web/ first."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect
from test_dynamic_push_queue import api_env as api_env
from test_dynamic_push_queue import feed as feed
from test_dynamic_push_queue import plugin as plugin
from test_dynamic_push_queue import poll, post
from test_pinned_push_queue import page as timeline_page
from test_pinned_push_queue import pins, reconnect, start
from test_push_admin_contract import _api

from admin.api.v1 import setup


@pytest.mark.parametrize("width", [1280, 390])
async def test_bilibili_dashboard_to_queue(feed, monkeypatch, width, tmp_path):
    assert Path("web/dist/index.html").exists(), "Build web/ first"
    monitor = await start(feed)
    await reconnect(feed)
    items, pin = timeline_page(300)
    items += [post(1001, age=14400), post(1002, age=600, video=True)]
    await poll(monitor, items, pin)
    env = feed.env
    monkeypatch.setattr(setup, "get_session", feed.d.session)
    assert not feed.posts and (await _api(env, "summary"))["pending_count"] == 3
    writes = []

    async def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "push.test":
            return await route.abort()
        if url.path == "/api/v1/monitors/system":
            return await route.fulfill(
                json=dict(
                    process_cpu_percent=1,
                    process_memory_mb=32,
                    cpu_count=1,
                    memory_used_mb=512,
                    memory_total_mb=2048,
                    disk_percent=0,
                    log_size_mb=1,
                    db_size_mb=1,
                )
            )
        if url.path.startswith("/api/") and not (
            url.path.startswith("/api/v1/push/")
            or url.path in ("/api/v1/setup/status", "/api/v1/auth/me")
        ):
            return await route.fulfill(
                json={
                    "bilibili": {"logged_in": False},
                    "qq": {"connected": True, "bot_count": 1, "bots": []},
                    "official_qq": {"connected": False, "configured": False},
                }
                if "/connections/" in url.path
                else {}
            )
        headers = env["admin_headers"].copy()
        if url.path.startswith("/api/v1/push/"):
            headers["X-Cyxcbot-Expected-Admin"] = request.headers[
                "x-cyxcbot-expected-admin"
            ]
        if request.method == "POST":
            writes.append(url.path)
        response = await env["client"].request(
            request.method,
            url.path + ("?" + url.query if url.query else ""),
            headers=headers,
            json=request.post_data_json if request.post_data else None,
        )
        await route.fulfill(
            status=response.status_code,
            body=response.content,
            content_type=response.headers.get("content-type"),
        )

    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel="chromium")
        try:
            view = await browser.new_page(viewport={"width": width, "height": 844})
            errors = []
            view.on("pageerror", lambda err: errors.append(str(err)))
            view.on(
                "console",
                lambda event: (
                    errors.append(event.text) if event.type == "error" else None
                ),
            )
            view.set_default_timeout(6000)
            await view.route("**/*", serve)
            await view.goto("http://push.test/")
            await expect(view.get_by_role("dialog")).to_contain_text("还有 3 条消息")
            await view.get_by_role("button", name="前往处理").click()
            await expect(view.locator("article")).to_have_count(3)
            assert view.url.endswith("/push/queue") and await view.title()
            assert not await view.locator("vite-error-overlay").count()
            assert not await view.locator("input:checked").count() and not writes
            pinned = view.locator("article").filter(has_text="发现置顶变更")
            await expect(pinned).to_contain_text("原帖发布")
            await view.screenshot(path=tmp_path / f"queue-{width}.png", full_page=True)
            await (
                view.locator("article")
                .filter(has_text="作品 1001")
                .get_by_role("button", name="保留")
                .click()
            )
            assert not writes
            await (
                view.locator("article")
                .filter(has_text="作品 1002")
                .get_by_role("button", name="忽略")
                .click()
            )
            await view.get_by_role("button", name="确认忽略").click()
            await expect(view.locator("article")).to_have_count(2)
            await pinned.get_by_role("button", name="放行", exact=True).click()
            async with view.expect_response(
                lambda r: r.url.endswith("/queue/release")
            ) as req:
                await view.get_by_role("button", name="确认放行").click()
            batch = (await (await req.value).json())["batch"]
            await feed.d.wait_for_batch(batch["id"])
            await view.get_by_role("button", name="刷新列表").click()
            await expect(view.locator("article")).to_have_count(1)
            assert not await pins(feed)
            assert len(feed.posts) == 1 and "置顶" in feed.posts[0][2]
            assert writes == ["/api/v1/push/queue/ignore", "/api/v1/push/queue/release"]
            await view.goto("http://push.test/push/records")
            await expect(view.locator("article")).to_have_count(2)
            await expect(
                view.locator("article").filter(has_text="作品 300")
            ).to_contain_text("成功")
            assert not errors, errors
        finally:
            await browser.close()
