"""Check that neither a stalled read nor an abort blocks other batches."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import Page, Route, async_playwright, expect
from push_confirmation import DIST


async def check_activity(page: Page, view: str) -> None:
    release = asyncio.Event()
    held = asyncio.Event()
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
        if key.endswith("/abort"):
            batch = int(key.split("/")[-2])
            writes.append(batch)
            if batch == 1:
                held.set()
                await release.wait()
            target = next(b for b in active if b["id"] == batch)
            target.update(abort_requested=True, execution_phase="stopping")
            await route.fulfill(status=202, json=dict(batch=target, pending_count=0))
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
        await expect(
            page.get_by_role("button", name="正在中止…", exact=True)
        ).to_have_count(2)
        assert writes == [1, 2] and not errors
    finally:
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
