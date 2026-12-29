"""Check that neither a stalled read nor an abort blocks other batches."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import Page, Route, async_playwright, expect
from push_confirmation import DIST


def running_batch(batch_id: int) -> dict:
    return dict(
        id=batch_id,
        status="running",
        total_items=1,
        completed_items=0,
        failed_items=0,
        aborted_items=0,
        interval_seconds=15,
    )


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
            # Recent batches alone must expose the first abort while the running feed fails.
            if view == "records" and active and not writes:
                await route.fulfill(status=503, json={})
                return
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
        active.append(running_batch(1))
        await page.clock.fast_forward(10500)
        await abort.click(timeout=4000)
        await asyncio.wait_for(held.wait(), 3)
        active.append(running_batch(2))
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
        active.append(running_batch(3))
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


async def check_abort_navigation(page: Page, status: int) -> None:
    sent = asyncio.Event()
    release = asyncio.Event()
    batch = running_batch(7)
    writes = []

    async def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            asset = path[1:] if path.startswith("/assets/") else "index.html"
            await route.fulfill(path=DIST / asset)
            return
        key = path.removeprefix("/api/v1/")
        if key == "push/batches/7/abort":
            writes.append(key)
            sent.set()
            await release.wait()
            result = dict(batch, abort_requested=True)
            if status == 200:
                result.update(status="aborted", execution_phase="finished")
            await route.fulfill(status=status, json=dict(batch=result, pending_count=0))
            return
        if key == "push/batches" and sent.is_set() and not release.is_set():
            await route.fulfill(status=503, json={})
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/summary": dict(pending_count=0, active_batches=1),
            # A stale poll after the acknowledgement cannot re-enable the button.
            "push/batches": dict(items=[batch]),
            "push/settings": dict(push_target_interval_seconds=15),
        }
        await route.fulfill(json=data.get(key, dict(items=[], total=0)))

    await page.route("**/*", serve)
    await page.goto("http://push.test/push/records")
    abort = page.get_by_role("button", name="中止批次", exact=True)
    pending = page.get_by_role("button", name="提交中止请求…", exact=True)
    try:
        await abort.click(timeout=4000)
        await asyncio.wait_for(sent.wait(), 3)
        await page.get_by_role("link", name="待发送", exact=True).click()
        await expect(page.get_by_text("运行批次列表不完整")).to_be_visible()
        await expect(pending).to_be_disabled()
        async with page.expect_response("**/push/batches?status=running*"):
            release.set()
        await expect(pending).to_have_count(0)
        await expect(abort).to_have_count(0)
        await expect(page.get_by_text("正在中止…", exact=True)).to_have_count(
            int(status == 202)
        )
        assert len(writes) == 1
    finally:
        release.set()
        await page.close()


async def check_paging(page: Page, view: str) -> None:
    tail_started = asyncio.Event()
    release_tail = asyncio.Event()
    reads = 0
    fail = False
    rows = [running_batch(i) for i in range(101, 0, -1)]

    async def serve(route: Route) -> None:
        nonlocal reads
        url = urlsplit(route.request.url)
        if not url.path.startswith("/api/v1/"):
            asset = url.path[1:] if url.path.startswith("/assets/") else "index.html"
            await route.fulfill(path=DIST / asset)
            return
        key = url.path.removeprefix("/api/v1/")
        if key == "push/batches" and "status=running" in url.query:
            if "before_id=2" not in url.query:
                await route.fulfill(json=dict(items=rows[:100], next_before_id=2))
            else:
                reads += 1
                if reads == 1:
                    tail_started.set()
                    await release_tail.wait()
                if fail:
                    await route.fulfill(status=503, json={})
                else:
                    await route.fulfill(
                        json=dict(items=rows[100:], next_before_id=None)
                    )
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/summary": dict(pending_count=0, active_batches=len(rows)),
            "push/batches": dict(items=rows[:10]),
            "push/settings": dict(push_target_interval_seconds=15),
        }
        await route.fulfill(json=data.get(key, dict(items=[], total=0)))

    await page.clock.install()
    await page.route("**/*", serve)
    await page.goto(f"http://push.test/push/{view}")
    abort = page.get_by_text("中止批次", exact=True)
    notice = page.get_by_text("运行批次列表不完整")
    try:
        await asyncio.wait_for(tail_started.wait(), 4)
        await expect(abort).to_have_count(100)
        await expect(abort.first).to_be_enabled()
        # The head keeps polling while a later cursor has not responded.
        rows[0]["abort_requested"] = True
        await page.clock.fast_forward(2200)
        await expect(page.get_by_text("正在中止…", exact=True)).to_be_visible()
        await page.clock.fast_forward(6100)
        await expect(notice).to_be_visible()
        await page.clock.fast_forward(2200)
        await expect(abort).to_have_count(100)
        await expect(page.get_by_text("补发批次 #1", exact=True)).to_be_visible()
        await expect(notice).to_have_count(0)
        assert reads >= 2
        # A subsequent failure of the same cursor cannot retire known rows.
        fail = True
        await page.clock.fast_forward(2200)
        await expect(notice).to_be_visible()
        await expect(page.get_by_text("补发批次 #1", exact=True)).to_be_visible()
    finally:
        release_tail.set()
        await page.close()


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium")
        try:
            for status in (200, 202):
                await check_abort_navigation(await browser.new_page(), status)
            for view in ("queue", "records"):
                await check_activity(await browser.new_page(), view)
                await check_paging(await browser.new_page(), view)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
