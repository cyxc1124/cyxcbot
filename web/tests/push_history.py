"""Exercise expanded delivery receipts against the built Web Admin."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright
from push_confirmation import DIST, message


def check_history(page: Page) -> None:
    item = dict(message(1), progress_version=1)
    batch = dict(
        id=7,
        status="running",
        total_items=1,
        completed_items=0,
        failed_items=0,
        aborted_items=0,
    )
    attempt = dict(
        batch_id=7,
        channel="onebot",
        target_type="group",
        target_id="10001",
        part_key="body:0",
        status="reserved",
        updated_at="2026-01-01T00:00:00Z",
    )
    detail = dict(item, records=[], delivery_attempts=[attempt])
    reads = 0
    delay = False
    fail = False
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def serve(route: Route) -> None:
        nonlocal reads
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        endpoint = path.removeprefix("/api/v1/")
        if endpoint == "push/queue/1":
            reads += 1
            if reads == 1 or fail:
                route.fulfill(status=503, json={})
            elif not delay:
                route.fulfill(json=detail)
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/queue": dict(items=[item], total=1, pending_total=1),
            "push/summary": dict(pending_count=1, active_batches=1),
            "push/settings": dict(push_target_interval_seconds=15),
            "push/batches": dict(items=[batch]),
        }
        route.fulfill(json=data.get(endpoint, {}))

    page.route("**/*", serve)
    page.clock.install()
    page.goto("http://push.test/push/queue")
    article = page.locator("article")
    expand = page.get_by_text("查看 1 个目标明细", exact=True)
    refresh = page.get_by_text("刷新列表", exact=True)
    expand.click()
    expect(article).to_contain_text("后端服务暂不可用")
    page.clock.fast_forward(1200)
    expect(article).to_contain_text("等待回执")

    # Another batch is active. Only a progress change should reload this idle item.
    before = reads
    with page.expect_response("**/push/queue?*"):
        page.clock.fast_forward(2200)
    assert reads == before
    item["progress_version"] = detail["progress_version"] = 2
    attempt["status"] = "confirmed"
    page.clock.fast_forward(2200)
    expect(article).to_contain_text("已确认送达")

    # An exhausted retry is recoverable even when both versions stay unchanged.
    fail = True
    with page.expect_response("**/push/queue/1"):
        refresh.click()
    expect(article).to_contain_text("后端服务暂不可用")
    fail = False

    # Manual refresh and active delivery both work without a new version.
    item["target_counts"].update(sending=1, pending=0)
    item["targets"][0].update(status="sending")
    attempt["status"] = "reserved"
    refresh.click()
    expect(article).to_contain_text("等待回执", timeout=1500)
    expect(article).to_contain_text("投递中")
    attempt["status"] = "confirmed"
    page.clock.fast_forward(2200)
    expect(article).to_contain_text("已确认送达")

    detail["version"] += 1
    refresh.click()
    expect(article).to_contain_text("消息状态已变化")
    expect(article).not_to_contain_text("已确认送达")

    # A blocked first read must not consume a manual refresh.
    page.get_by_text("收起目标明细", exact=True).click()
    delay = True
    with page.expect_request("**/push/queue/1"):
        expand.click()
    detail["version"] = item["version"]
    delay = False
    with page.expect_event(
        "requestfailed",
        predicate=lambda r: r.url.endswith("/push/queue/1"),
        timeout=2500,
    ):
        refresh.click()
    expect(article).to_contain_text("已确认送达")
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        check_history(browser.new_page())
        browser.close()
