"""Exercise the built push center with Playwright and simulated API responses."""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"


def message(item_id: int, version: int = 1) -> dict:
    return dict(
        id=item_id,
        version=version,
        status="pending",
        platform="bilibili",
        event_type="dynamic",
        source_name=f"作者 {item_id}",
        summary=f"消息 {item_id}",
        targets=[
            dict(
                channel="onebot",
                target_type="group",
                target_id="10001",
                status="pending",
            )
        ],
        target_counts=dict(total=1, pending=1, sent=0),
    )


def check_actions(page: Page) -> None:
    visible = [message(1), message(2, 3)]
    writes = []
    batch = dict(
        id=7,
        status="running",
        completed_items=0,
        failed_items=0,
        aborted_items=0,
        total_items=2,
    )
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        endpoint = path.removeprefix("/api/v1/")
        if route.request.method == "POST":
            writes.append((endpoint, route.request.post_data_json))
            if endpoint.endswith("/abort"):
                batch["status"] = "aborted"
                route.fulfill(json=dict(batch=batch, pending_count=len(visible)))
            else:
                route.fulfill(
                    json=dict(
                        results=[dict(status="conflict", message="记录已变化")],
                        accepted_ids=[],
                        ignored_ids=[],
                    )
                )
            return
        if endpoint == "push/queue" and batch["status"] == "aborted":
            # A failed list refresh cannot resurrect the aborted batch.
            route.fulfill(status=503, json={})
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review"),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/queue": dict(items=visible, total=len(visible), page=1, page_size=20),
            "push/queue/2": dict(
                message(2, 5),
                targets=[
                    dict(
                        message(2)["targets"][0], target_id="222222", status="uncertain"
                    )
                ],
            ),
            "push/records": dict(
                items=[
                    dict(
                        **message(2),
                        queue_item_id=2,
                        can_re_release=True,
                        outcome="failed",
                    )
                ],
                total=1,
            ),
            "push/summary": dict(pending_count=len(visible)),
            "push/settings": dict(push_target_interval_seconds=15),
            "push/batches": dict(items=[batch]),
        }
        route.fulfill(json=data.get(endpoint, {}))

    page.route("**/*", serve)
    page.clock.install()
    page.goto("http://push.test/push/queue")
    dialog = page.get_by_role("dialog")
    page.get_by_label("全选本页").check()
    page.get_by_text("批量放行 (2)").click()
    expect(dialog).to_contain_text("补发 2 条")
    visible[:] = [message(3), message(1, 2)]
    page.clock.fast_forward(2200)
    expect(page.get_by_text("消息 3", exact=True)).to_be_attached()
    expect(dialog).to_contain_text("补发 2 条")
    page.get_by_text("确认放行", exact=True).click()
    expect(dialog).not_to_be_visible()
    first_id = writes[0][1]["command_id"]
    assert first_id
    assert writes == [
        (
            "push/queue/release",
            dict(
                items=[dict(id=1, version=1), dict(id=2, version=3)],
                at_all=False,
                allow_uncertain=False,
                command_id=first_id,
            ),
        )
    ]
    page.get_by_label("选择消息 作者 3").check()
    page.get_by_text("忽略选中 (1)").click()
    page.get_by_text("确认忽略", exact=True).click()
    expect(dialog).not_to_be_visible()
    assert writes[-1] == (
        "push/queue/ignore",
        dict(items=[dict(id=3, version=1)], reason=""),
    )
    with page.expect_response("**/push/batches/7/abort"):
        page.get_by_text("中止批次", exact=True).click()
    expect(page.get_by_text("补发批次 #7", exact=True)).not_to_be_visible()
    expect(page.get_by_text("中止批次", exact=True)).not_to_be_visible()
    assert writes[-1][0] == "push/batches/7/abort"
    expect(page.get_by_text("后端服务暂不可用", exact=False).first).to_be_visible()
    expect(page.get_by_text("补发批次 #7", exact=True)).not_to_be_visible()
    page.goto("http://push.test/push/records")
    page.get_by_text("再次放行", exact=True).click()
    expect(dialog).to_contain_text("消息 2")
    expect(dialog).to_contain_text("消息可能已送达")
    expect(dialog).to_contain_text("222222")
    expect(dialog).not_to_contain_text("10001")
    expect(page.get_by_text("确认放行", exact=True)).to_be_disabled()
    page.get_by_label("我已核实，确认重发这些消息").check()
    expect(page.get_by_text("确认放行", exact=True)).to_be_enabled()
    page.get_by_text("确认放行", exact=True).click()
    expect(dialog).not_to_be_visible()
    second_id = writes[-1][1]["command_id"]
    assert second_id and second_id != first_id
    assert writes[-1] == (
        "push/queue/release",
        dict(
            items=[dict(id=2, version=5)],
            at_all=False,
            allow_uncertain=True,
            command_id=second_id,
        ),
    )
    assert len(writes) == 4
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as browser_api:
        browser = browser_api.chromium.launch(channel="chromium")
        for width, height in ((1280, 800), (390, 844)):
            check_actions(browser.new_page(viewport=dict(width=width, height=height)))
        browser.close()
