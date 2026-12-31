"""Exercise confirmation, cancellation and immediate switches with simulated APIs."""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"


def check_confirmations(page: Page) -> None:
    writes: list[Route] = []
    group = dict(
        group_id="10001",
        group_name="测试群",
        member_count=2,
        customized=True,
        editable=True,
        video_enabled=True,
        send_video_enabled=True,
        live_enabled=False,
        dynamic_enabled=True,
    )
    settings = dict(
        ai_image_openai_api_key=dict(configured=True, preview=None),
        ai_image_cache_enabled=True,
        ai_image_cache_max_entries=500,
    )
    data = {
        "setup/status": dict(initialized=True),
        "auth/me": dict(username="tester", is_admin=True),
        "connections/bots": dict(qq=dict(connected=True), official_qq={}),
        "settings": settings,
        "ai-image/cache": dict(
            items=[], total=150, unedited_total=125, page=1, page_size=1
        ),
        "link-parser/policies/groups": dict(
            group_list_available=True,
            groups=[group, dict(group, group_id="10002", editable=False)],
        ),
    }

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if route.request.method != "GET":
            writes.append(route)
        elif path.startswith("/api/v1/"):
            route.fulfill(json=data.get(path.removeprefix("/api/v1/"), {}))
        else:
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)

    page.route("**/*", serve)
    dialog = page.get_by_role("dialog")

    def confirm(action: str, detail: str, label: str) -> Route:
        button = page.get_by_role("button", name=action, exact=True).first
        button.click()
        expect(dialog).to_contain_text(detail)
        expect(dialog.get_by_text("取消", exact=True)).to_be_focused()
        page.keyboard.press("Escape")
        expect(button).to_be_focused()
        button.click()
        dialog.get_by_text("取消", exact=True).click()
        expect(dialog).not_to_be_visible()
        assert not writes
        button.click()
        with page.expect_request(lambda request: request.method != "GET"):
            dialog.get_by_text(label, exact=True).click()
        expect(dialog.get_by_text("处理中…")).to_be_disabled()
        page.keyboard.press("Escape")
        expect(dialog).to_be_visible()
        assert len(writes) == 1
        return writes.pop()

    page.goto("http://admin.test/ai-image/sources")
    clear = confirm("清除检测密钥", "OpenAI C2PA", "确认清除")
    assert clear.request.post_data_json == {"ai_image_openai_api_key": ""}
    clear.fulfill(json=dict(settings, ai_image_openai_api_key=dict(configured=False)))
    expect(dialog).not_to_be_visible()

    page.goto("http://admin.test/ai-image/cache")
    page.get_by_label("未修改记录上限").fill("100")
    save = confirm("保存设置", "预计立即清理 25 条记录", "确认保存并清理")
    assert save.request.post_data_json["ai_image_cache_max_entries"] == 100
    save.fulfill(json=dict(settings, ai_image_cache_max_entries=100))
    expect(dialog).not_to_be_visible()

    page.goto("http://admin.test/bilibili/parser")
    for action, detail, label in [
        ("恢复默认", "10001", "确认恢复"),
        ("关闭可编辑项", "1 个可编辑群组", "确认关闭"),
    ]:
        reset = confirm(action, detail, label)
        assert reset.request.method == "DELETE"
        assert reset.request.url.endswith("/link-parser/policies/groups/10001")
        reset.fulfill(status=409, json={"detail": "模拟保存冲突"})
        expect(dialog).not_to_be_visible()

    with page.expect_request(lambda request: request.method == "PUT"):
        page.get_by_role("switch", name="10001 发送视频").click()
    expect(dialog).not_to_be_visible()
    assert len(writes) == 1
    writes.pop().fulfill(json=dict(item=dict(group, send_video_enabled=False)))


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        check_confirmations(browser.new_page(locale="zh-CN"))
        browser.close()
