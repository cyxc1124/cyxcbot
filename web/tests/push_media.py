"""Verify media changes between reading a release preview and confirming it."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright
from push_confirmation import DIST, message


def check_media(page: Page, *, history: bool) -> None:
    item = dict(message(1), media_status="available", media_note=None)
    writes = []
    reads = []
    unavailable = False

    def serve(route: Route) -> None:
        request = route.request
        path = urlsplit(request.url).path
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        endpoint = path.removeprefix("/api/v1/")
        if request.method == "POST":
            writes.append(request.post_data_json)
            route.fulfill(json=dict(results=[], accepted_ids=[1], batch=None))
            return
        if endpoint == "push/queue/1":
            reads.append(endpoint)
            if unavailable:
                route.fulfill(status=503, json={})
            else:
                route.fulfill(json=item)
            return
        data = {
            "setup/status": {"initialized": True},
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/settings": dict(release_interval_seconds=15),
            "push/summary": dict(pending_count=1),
            "push/queue": dict(items=[item], total=1, pending_total=1),
            "push/records": dict(
                items=[
                    dict(item, queue_item_id=1, can_re_release=True, outcome="failed")
                ],
                total=1,
            ),
            "push/batches": dict(items=[]),
        }
        route.fulfill(json=data.get(endpoint, {}))

    page.route("**/*", serve)
    page.clock.install()
    page.goto("http://push.test/push/" + ("records" if history else "queue"))
    page.get_by_role(
        "button", name="再次放行" if history else "放行", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    confirm = dialog.get_by_role("button", name="确认放行")
    expect(confirm).to_be_enabled()
    expect(dialog).not_to_contain_text("仅发送文字")
    unavailable = True
    confirm.click()
    expect(dialog).to_contain_text("无法核实媒体状态")
    assert not writes
    unavailable = False
    item.update(media_status="missing", media_note="原图已删除")
    confirm.click()
    expect(dialog).to_contain_text("媒体状态已变化")
    expect(dialog).to_contain_text("原图已删除")
    expect(dialog).to_contain_text("仅发送文字")
    assert not writes
    confirm.click()
    expect(dialog).not_to_be_visible()
    assert len(reads) == 3 + int(history)
    assert len(writes) == 1 and writes[0]["items"] == [dict(id=1, version=1)]
    assert not writes[0]["allow_uncertain"]


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        for history, width in [(False, 1280), (True, 390)]:
            check_media(
                browser.new_page(viewport=dict(width=width, height=844)),
                history=history,
            )
        browser.close()
