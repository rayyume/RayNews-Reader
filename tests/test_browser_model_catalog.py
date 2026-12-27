"""Exercise model discovery in all four admin forms, using example services."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect
import pytest

from test_browser_daily_summary_config import browser, setup_page
from tts_service import DEFAULT_CONFIG


@pytest.mark.parametrize("width", [1280, 390])
def test_admin_model_menus(browser, width):
    context, page, _, errors, logs = setup_page(browser, width)
    menus = {
        "sysAi": ("systemapi", "system-ai-config", "chat.example.test", ["chat-standard", "chat-pro"]),
        "tts": ("tts", "tts-config", "voice.example.test", ["kokoro", "voice-reader"]),
        "podcastTts": ("podcast", "podcast/tts-config", "podcast.example.test", ["kokoro", "voice-news"]),
        "podcastAsr": ("podcast", "podcast/asr-config", "asr.example.test", ["sensevoice", "asr-news"]),
    }
    profiles = {}
    catalogs = {}
    for prefix, (_, path, host, ids) in menus.items():
        config = {"endpoint": "https://" + host + "/v1", "model": ids[0], "enabled": True}
        if prefix in ("tts", "podcastTts"):
            config = {**DEFAULT_CONFIG, **config, "auth_type": "authorization", "has_authorization": True,
                      "available": True}
        else:
            config.update(has_api_key=True, provider_type="openai", provider="Example")
        profiles[path] = config
        catalogs[path] = ids
    writes = []

    def route(r):
        req = r.request
        path = urlsplit(req.url).path.removeprefix("/admin/")
        if path.endswith("/models"):
            source = path.removesuffix("/models")
            assert req.method == "POST" and req.post_data_json["endpoint"] == profiles[source]["endpoint"]
            r.fulfill(json={"models": catalogs[source]})
        elif path in profiles:
            if req.method == "PUT":
                writes.append((path, req.post_data_json["model"]))
                profiles[path]["model"] = req.post_data_json["model"]
            r.fulfill(json=profiles[path])
        elif path == "podcast/settings":
            r.fulfill(json={"settings": {"enabled": True, "speech_tuning": True},
                            "generate_at": "08:15", "timezone": "Asia/Shanghai"})
        elif path == "podcast/distribution":
            r.fulfill(json={"settings": {}, "feed_sync": {"state": "pending"}})
        else:
            r.fallback()

    context.route("**/admin/**", route)
    save_buttons = {"sysAi": "保存接口配置", "tts": "保存语音配置",
                    "podcastTts": "保存语音设置", "podcastAsr": "保存识别设置"}
    try:
        page.evaluate("openAdminSettings();switchAdminTab('ai')")
        for prefix, (tab, path, _, ids) in menus.items():
            page.evaluate("tab => switchAdminAiTab(tab)", tab)
            model = page.locator("#" + prefix + "Model")
            choices = page.locator("#" + prefix + "Choices")
            expect(model).to_have_value(ids[0])
            expect(page.locator("#" + prefix + "Endpoint")).to_have_value(profiles[path]["endpoint"])
            page.locator("#" + prefix + "Fetch").click()
            expect(choices).to_be_visible()
            assert choices.locator("option").all_text_contents()[1:] == ids
            if folder := os.getenv("RAYNEWS_MODEL_SCREENSHOTS"):
                anchor = {"sysAi": "#sysAiProviderType", "tts": "#ttsEnabled",
                          "podcastTts": "#podcastTtsForm", "podcastAsr": "#podcastSpeechTuning"}[prefix]
                if prefix in ("sysAi", "tts"):
                    page.locator("#adminSettingsBody").evaluate("el => el.scrollTop = 0")
                else:
                    page.locator(anchor).evaluate("el => el.scrollIntoView({block:'start', behavior:'instant'})")
                close = page.locator("#adminSettingsStatus .settings-toast-close")
                if close.is_visible():
                    close.click()
                page.mouse.move(1, 1)
                page.wait_for_timeout(250)
                page.locator("#adminSettingsOverlay > .ai-panel").screenshot(
                    path=str(Path(folder) / f"{prefix}-{width}.png"), animations="disabled")
            choices.select_option(ids[1])
            expect(model).to_have_value(ids[1])
            assert not any(item[0] == path for item in writes)
            with page.expect_response(lambda r: r.url.endswith("/" + path) and r.request.method == "PUT"):
                page.get_by_role("button", name=save_buttons[prefix], exact=True).click(timeout=3500)
            assert writes[-1] == (path, ids[1])
            expect(choices).to_be_hidden()
            expect(model).to_have_value(ids[1])
            page.locator("#" + prefix + "Fetch").click()
            expect(choices).to_be_visible()
            page.locator("#" + prefix + "Endpoint").fill("https://changed.example.test/v1")
            expect(choices).to_be_hidden()
        assert not errors and not logs
    finally:
        context.close()
