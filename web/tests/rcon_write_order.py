"""Exercise RCON row isolation, out-of-order responses and navigation during writes."""

from copy import deepcopy
from urllib.parse import urlsplit

from admin_interactions import wait_for_writes
from playwright.sync_api import Locator, Page, Route, expect, sync_playwright
from unsaved_changes import BASE, DIST, fixtures


def check_updates(page: Page, *, custom: bool):
    data = fixtures()
    data["rust-rcon/policies/groups"] = dict(groups=[], group_list_available=True)
    endpoint = "rust-rcon/" + ("custom-commands" if custom else "bindings")
    path = "/rust/remote/" + ("custom" if custom else "servers")
    items = data[endpoint]["items"] if custom else data[endpoint]
    items[0]["name"] = "第一条"
    items.append(dict(items[0], id=2, name="第二条"))
    if not custom:
        items[1]["alias"] = "demo2"

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    writes: list[Route] = []
    held: list[Route] = []
    reads = 0
    pause = False

    def serve(route: Route):
        nonlocal reads, pause
        url = urlsplit(route.request.url)
        if url.hostname != urlsplit(BASE).hostname:
            route.abort()
            return
        if not url.path.startswith("/api/v1/"):
            asset = url.path[1:] if url.path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        key = url.path.removeprefix("/api/v1/")
        if route.request.method != "GET":
            writes.append(route)
            return
        if key == endpoint:
            reads += 1
            if pause:
                pause = False
                held.append(route)
                return
        route.fulfill(json=data.get(key, {}))

    page.route("**/*", serve)
    page.goto(BASE + path)

    def row(name: str):
        return page.get_by_role("row").filter(
            has=page.get_by_role("cell", name=name, exact=True)
        )

    def submit(control: Locator, item_id: int, patch: dict):
        control.click()
        wait_for_writes(page, writes)
        route = writes.pop()
        assert route.request.method == "PATCH"
        assert route.request.url == f"{BASE}/api/v1/{endpoint}/{item_id}"
        assert route.request.post_data_json == patch
        return route

    def rename(name: str, item_id: int, new_name: str):
        row(name).get_by_role("button", name="编辑", exact=True).click()
        field = (
            page.get_by_label("指令名", exact=True)
            if custom
            else page.locator("#rcon-name")
        )
        field.fill(new_name)
        save = page.get_by_role(
            "button", name="保存" if custom else "保存更改", exact=True
        )
        request = submit(save, item_id, {"name": new_name})
        items[item_id - 1]["name"] = new_name
        request.fulfill(json=items[item_id - 1])
        expect(row(new_name).get_by_role("switch")).to_have_attribute(
            "aria-checked", "false"
        )

    # Commit both toggles but hold the first response through the second row's edit.
    first = row("第一条")
    second = row("第二条")
    first_write = submit(first.get_by_role("switch"), 1, {"enabled": False})
    items[0]["enabled"] = False
    second_write = submit(second.get_by_role("switch"), 2, {"enabled": False})
    for pending in (first, second):
        expect(pending.get_by_role("switch")).to_be_disabled()
        expect(pending.get_by_role("button", name="编辑")).to_be_disabled()
        expect(pending.get_by_role("button", name="删除")).to_be_disabled()
    items[1]["enabled"] = False
    second_write.fulfill(json=items[1])
    expect(second.get_by_role("switch")).to_have_attribute("aria-checked", "false")
    expect(first.get_by_role("button", name="编辑")).to_be_disabled()
    rename("第二条", 2, "改名二")
    first_write.fulfill(json=items[0])
    expect(first.get_by_role("switch")).to_have_attribute("aria-checked", "false")
    expect(row("改名二").get_by_role("switch")).to_have_attribute(
        "aria-checked", "false"
    )

    page.reload()
    expect(first.get_by_role("switch")).to_have_attribute("aria-checked", "false")
    expect(row("改名二").get_by_role("switch")).to_have_attribute(
        "aria-checked", "false"
    )

    # Let the GET after renaming row one return after a newer row two toggle.
    pause = True
    rename("第一条", 1, "改名一")
    wait_for_writes(page, held)
    stale = deepcopy(data[endpoint])
    other = row("改名二").get_by_role("switch")
    enable = submit(other, 2, {"enabled": True})
    items[1]["enabled"] = True
    enable.fulfill(json=items[1])
    expect(other).to_be_checked()
    with page.expect_request_finished(
        lambda request: request.url.endswith("/" + endpoint)
    ):
        held.pop().fulfill(json=stale)
    expect(row("改名一").get_by_role("switch")).to_have_attribute(
        "aria-checked", "false"
    )
    expect(other).to_be_checked()

    # An unsuccessful toggle releases all three controls and permits a retry.
    failed = submit(other, 2, {"enabled": False})
    failed.fulfill(status=503, json={})
    expect(other).to_be_enabled()
    expect(other).to_be_checked()
    expect(row("改名二").get_by_role("button", name="编辑")).to_be_enabled()
    expect(row("改名二").get_by_role("button", name="删除")).to_be_enabled()

    # A remounted list must wait for the pending write before reading again.
    pending = submit(other, 2, {"enabled": False})
    before = reads
    page.locator('main nav a[href="/rust/remote/groups"]').click()
    expect(page.get_by_text("暂无已启用群消息的群组", exact=False)).to_be_visible()
    page.locator(f'main nav a[href="{path}"]').click()
    expect(page.locator("main").get_by_role("status", name="加载中")).to_be_visible()
    assert reads == before
    items[1]["enabled"] = False
    pending.fulfill(json=items[1])
    expect(other).to_have_attribute("aria-checked", "false")
    expect(row("改名一").get_by_role("switch")).to_have_attribute(
        "aria-checked", "false"
    )
    assert reads > before and not writes and not held and not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        for custom in (False, True):
            page = browser.new_page(locale="zh-CN", service_workers="block")
            page.set_default_timeout(5000)
            check_updates(page, custom=custom)
            page.close()
        browser.close()
