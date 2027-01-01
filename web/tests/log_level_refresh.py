"""Two tabs share an isolated settings fixture and the built Web Admin."""

from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page, Route, expect, sync_playwright
from unsaved_changes import BASE, DIST, fixtures


def check_refresh(context: BrowserContext) -> None:
    data = fixtures()
    data["settings"].update(log_level="INFO", log_file_level="INFO")
    data["logs/recent"] = dict(items=[], total_buffered=0, log_session_id="test")
    writes = []

    def serve(route: Route) -> None:
        url = urlsplit(route.request.url)
        if url.hostname != urlsplit(BASE).hostname:
            route.abort()
        elif url.path == "/logs":
            route.fulfill(path=DIST / "index.html")
        elif url.path == "/api/v1/logs/stream":
            route.fulfill(content_type="text/event-stream", body=": ping\n\n")
        elif url.path.startswith("/api/v1/"):
            key = url.path.removeprefix("/api/v1/")
            if route.request.method != "GET":
                assert (route.request.method, key) == ("PATCH", "settings")
                patch = route.request.post_data_json
                writes.append(patch)
                data[key].update(patch)
            route.fulfill(json=data.get(key, {}))
        else:
            asset = DIST / url.path.lstrip("/")
            if asset.is_file():
                route.fulfill(path=asset)
            else:
                route.fulfill(status=404)

    def output(page: Page):
        return page.locator('section[aria-label="日志输出级别"]')

    def toggle(page: Page) -> None:
        page.get_by_role("button", name="显示选项", exact=True).click()

    context.route("**/*", serve)
    viewer, editor = context.new_page(), context.new_page()
    for page in (viewer, editor):
        page.goto(BASE + "/logs")
        toggle(page)
        expect(output(page)).to_contain_text("终端 INFO · 文件 INFO")

    viewer.get_by_role("searchbox").fill("保留筛选")
    output(editor).locator('label:has(input[name="log_level"][value="ERROR"])').click()
    expect(output(editor)).to_contain_text("终端 ERROR · 文件 INFO")
    viewer.get_by_role("button", name="刷新日志", exact=True).click()
    expect(output(viewer)).to_contain_text("终端 ERROR · 文件 INFO")
    expect(viewer.get_by_role("searchbox")).to_have_value("保留筛选")

    toggle(viewer)
    output(editor).locator(
        'label:has(input[name="log_file_level"][value="DEBUG"])'
    ).click()
    expect(output(editor)).to_contain_text("终端 ERROR · 文件 DEBUG")
    toggle(viewer)
    expect(output(viewer)).to_contain_text("终端 ERROR · 文件 DEBUG")
    output(viewer).locator('label:has(input[name="log_level"][value="INFO"])').click()
    expect(output(viewer)).to_contain_text("终端 INFO · 文件 DEBUG")
    assert writes == [
        {"log_level": "ERROR"},
        {"log_file_level": "DEBUG"},
        {"log_level": "INFO"},
    ]


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        context = browser.new_context(locale="zh-CN", service_workers="block")
        context.set_default_timeout(5000)
        check_refresh(context)
        browser.close()
