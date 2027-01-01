"""Check the roster sent for implicit full enablement on both message policy pages."""

from urllib.parse import urlsplit

from admin_interactions import BASE, DIST, button, wait_for_writes
from playwright.sync_api import Page, Route, expect, sync_playwright


def check_roster(page: Page, groups: bool) -> None:
    path, endpoint, roster, kind, available = (
        ("groups", "groups/message-policy", "groups", "group", "group_list_available")
        if groups
        else (
            "friends",
            "private/message-policy",
            "users",
            "user",
            "friend_list_available",
        )
    )
    field = f"enabled_{kind}_ids"
    ids = ["1001", "official_B"]
    data = {
        "setup/status": {"initialized": True},
        "auth/me": dict(id=1, username="tester", is_admin=True),
        "connections/bots": dict(qq=dict(connected=True), official_qq={}),
        "push/summary": dict(pending_count=0, channels={}),
    }
    pending: list[Route] = []
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def serve(route: Route):
        url = urlsplit(route.request.url)
        if url.hostname != urlsplit(BASE).hostname:
            route.abort()
            return
        if not url.path.startswith("/api/v1/"):
            asset = url.path.lstrip("/")
            route.fulfill(
                path=DIST / (asset if asset.startswith("assets/") else "index.html")
            )
            return
        if route.request.method != "GET":
            pending.append(route)
            return
        key = url.path.removeprefix("/api/v1/")
        if key == endpoint:
            rows = [
                {
                    f"{kind}_id": i,
                    "group_name": i,
                    "nickname": i,
                    "source": "onebot" if i.isdigit() else "official",
                }
                for i in ids
            ]
            data[key] = {
                roster: rows,
                available: True,
                "revision": 0,
                "restrict": True,
                field: ["1001", "historical"],
                "onebot_list_status": "ok",
            }
        route.fulfill(json=data.get(key, {}))

    page.route("**/*", serve)
    page.goto(f"{BASE}/{path}")
    # Even a filtered individual switch uses the entire roster, not just search hits.
    page.get_by_role("searchbox").fill("official_B")
    toggle = page.locator("tbody").get_by_role("switch")
    expect(toggle).not_to_be_checked()
    before = ids.copy()
    ids.append("1003")
    toggle.click()
    wait_for_writes(page, pending)
    stale = pending.pop()
    assert stale.request.url == f"{BASE}/api/v1/{endpoint}"
    body = stale.request.post_data_json
    assert not body["restrict"] and body["expected_roster_ids"] == before
    stale.fulfill(
        status=409, json={"detail": "会话名单已变化，未保存。请刷新页面核对后重试。"}
    )
    expect(page.get_by_text("会话名单已变化", exact=False).first).to_be_visible()
    expect(toggle).not_to_be_checked()

    page.reload()
    row = page.locator("tbody tr").filter(has_text="official_B")
    row.get_by_role("switch").click()
    wait_for_writes(page, pending)
    single = pending.pop()
    body = single.request.post_data_json
    assert body["restrict"] and "expected_roster_ids" not in body
    assert set(body[field]) == {"1001", "historical", "official_B"}
    single.fulfill(json={**data[endpoint], **body, "revision": 1})
    expect(row.get_by_role("switch")).to_be_enabled()
    expect(
        page.locator("tbody tr").filter(has_text="1003").get_by_role("switch")
    ).not_to_be_checked()
    button(page, "全部启用").click()
    wait_for_writes(page, pending)
    explicit = pending.pop()
    body = explicit.request.post_data_json
    assert not body["restrict"] and "expected_roster_ids" not in body
    explicit.fulfill(json={**data[endpoint], **body, "revision": 2})
    expect(page.get_by_text("全部允许", exact=True)).to_be_visible()
    assert not pending and not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        for groups in [True, False]:
            check_roster(browser.new_page(), groups)
        browser.close()
