"""Account settings → confirm device revocation → refreshed device list."""
import pytest
from playwright.sync_api import expect
from test_browser_tts import browser, setup_page


@pytest.mark.parametrize("width,height", [(390, 844), (1280, 800)])
def test_manage_devices(browser, width, height, tmp_path):
    context, page, _, _, errors, control = setup_page(browser, {"width": width, "height": height})
    devices = [{"id": "abc12345" * 4, "created_at": "2027-01-01T10:00:00+08:00", "email_status": "accepted"}]
    requests = []

    def handle(route):
        request = route.request
        assert request.headers.get("authorization") == "Bearer mock"
        requests.append(request.method)
        if request.method == "DELETE":
            assert request.url.endswith("/" + devices[0]["id"])
            devices.clear()
            route.fulfill(json={"ok": True})
        else:
            route.fulfill(json={"items": devices})

    try:
        page.route("**/auth/ios/bindings**", handle)
        assert page.url.startswith("http://raynews.test/") and "RayNews" in page.title()
        page.evaluate("openSettings()")
        area = page.locator("#iosBindings")
        expect(area).to_contain_text("abc12345")
        expect(area).to_contain_text("邮件服务已接受")
        assert area.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.screenshot(path=tmp_path / "devices.png", animations="disabled")
        page.once("dialog", lambda dialog: dialog.dismiss())
        area.get_by_role("button", name="撤销").click()
        assert requests == ["GET"]
        page.once("dialog", lambda dialog: dialog.accept())
        area.get_by_role("button", name="撤销").click()
        expect(area).to_contain_text("暂无已绑定")
        assert requests == ["GET", "DELETE", "GET"]
        assert not errors and not control["console_logs"]
    finally:
        context.close()
