"""Check that neither a stalled read nor an abort blocks other batches."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import Page, Route, async_playwright, expect
from push_confirmation import DIST


async def check_activity(page: Page, view: str) -> None:
    release = asyncio.Event()
    held = asyncio.Event()
    checked = asyncio.Event()
    blocked = asyncio.Event()
    allow_late_response = asyncio.Event()
    settled = asyncio.Event()
    writes = []
    active = []
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    async def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            await route.fulfill(path=DIST / asset)
            return
        key = path.removeprefix("/api/v1/")
        if key == "push/settings":
            await release.wait()
        if key == "push/batches/1":
            checked.set()
            await route.fulfill(json=active[0])
            return
        if key == "push/batches" and "status=running" in route.request.url:
            if writes == [1, 2, 1] and not blocked.is_set():
                blocked.set()
                await release.wait()
            if allow_late_response.is_set():
                await release.wait()
            await route.fulfill(
                json=dict(items=[b for b in active if b["status"] == "running"])
            )
            return
        if key.endswith("/abort"):
            batch = int(key.split("/")[-2])
            writes.append(batch)
            if batch == 1 and not held.is_set():
                held.set()
                await release.wait()
            target = next(b for b in active if b["id"] == batch)
            target.update(abort_requested=True, execution_phase="stopping")
            response = dict(batch=target.copy(), pending_count=0)
            if batch == 3:
                target.update(status="completed", execution_phase="finished")
                settled.set()
                await allow_late_response.wait()
            await route.fulfill(status=202, json=response)
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/queue": dict(items=[], total=0, pending_total=0),
            "push/records": dict(items=[], total=0),
            "push/summary": dict(pending_count=0, active_batches=len(active)),
            "push/batches": dict(items=active),
            "push/settings": dict(push_target_interval_seconds=15),
        }
        await route.fulfill(json=data.get(key, {}))

    def add(batch_id):
        active.append(
            dict(
                id=batch_id,
                status="running",
                total_items=1,
                completed_items=0,
                failed_items=0,
                aborted_items=0,
                interval_seconds=15,
            )
        )

    await page.clock.install()
    await page.route("**/*", serve)
    await page.goto(f"http://push.test/push/{view}")
    abort = page.get_by_role("button", name="中止批次", exact=True)
    submitting = page.get_by_role("button", name="提交中止请求…", exact=True)
    stopping = page.get_by_role("button", name="正在中止…", exact=True)
    try:
        await page.get_by_text(
            "当前没有待发送的消息" if view == "queue" else "暂无匹配的发送记录。",
            exact=True,
        ).wait_for()
        add(1)
        await page.clock.fast_forward(10500)
        await abort.click(timeout=4000)
        await asyncio.wait_for(held.wait(), 3)
        add(2)
        await page.clock.fast_forward(2200)
        await expect(page.get_by_text("补发批次 #2", exact=True)).to_be_visible()
        await abort.click(timeout=4000)
        await expect(stopping).to_have_count(1)
        await expect(submitting).to_be_disabled()
        await page.clock.fast_forward(6100)
        await asyncio.wait_for(checked.wait(), 3)
        await expect(abort).to_be_enabled()
        assert writes == [1, 2]
        await abort.click(timeout=4000)
        await expect(stopping).to_have_count(2)

        # A stuck poll should not need a manual refresh to discover batch 3.
        await asyncio.wait_for(blocked.wait(), 3)
        add(3)
        await page.clock.fast_forward(8100)
        await page.wait_for_timeout(100)
        await page.clock.fast_forward(2200)
        await abort.click(timeout=4000)
        await asyncio.wait_for(settled.wait(), 3)
        await page.clock.fast_forward(2200)
        third = page.get_by_text("补发批次 #3", exact=True)
        await expect(third).to_have_count(0)
        async with page.expect_response("**/push/batches/3/abort"):
            allow_late_response.set()
        await page.wait_for_timeout(150)
        await expect(third).to_have_count(0)
        await expect(stopping).to_have_count(2)
        assert writes == [1, 2, 1, 3] and not errors
    finally:
        allow_late_response.set()
        release.set()
        await page.wait_for_timeout(100)
        await page.close()


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium")
        try:
            for view in ("queue", "records"):
                await check_activity(await browser.new_page(), view)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
