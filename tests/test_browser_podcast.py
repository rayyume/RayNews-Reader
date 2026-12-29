from io import BytesIO
import os
from pathlib import Path
import wave

from playwright.sync_api import expect
import pytest

from tts_service import DEFAULT_CONFIG
from test_browser_daily_summary_config import browser, setup_page


@pytest.mark.parametrize("width", [390, 1280])
def test_podcast_menu_saves_schedule_and_independent_voice_and_tests_audio(browser, width, tmp_path):
    context, page, _, errors, logs = setup_page(browser, width)
    if width == 390:
        page.set_viewport_size({"width": width, "height": 844})
    schedule = {"enabled": False, "generate_at": "08:15"}
    asr = {"endpoint": "", "has_api_key": False, "model": ""}
    reject_tuning = False
    voice = {**DEFAULT_CONFIG, "has_authorization": False, "has_password": False, "available": False}
    voice_writes, test_requests, episodes = [], [], []
    release = {"endpoint": "", "bucket": "", "public_origin": "", "cover_url": "", "owner_email": "",
               "use_admin_email": True}
    today = []
    playback = []
    release_writes = []
    release_tests = []
    wave_bytes = BytesIO()
    with wave.open(wave_bytes, "wb") as sample:
        sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        sample.writeframes(bytes(32000))
    episode_bytes = BytesIO()
    with wave.open(episode_bytes, "wb") as sample:
        sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        sample.writeframes(bytes(4 * 32000))

    def route(handler):
        request = handler.request
        assert request.headers["authorization"] == "Bearer mock"
        if request.url.endswith("/asr-config/models"):
            assert request.method == "POST"
            handler.fulfill(json={"models": ["sensevoice", "whisper-1"]})
        elif request.url.endswith("/asr-config/test"):
            assert request.method == "POST" and not request.post_data
            handler.fulfill(json={"ok": True, "timestamps": 12})
        elif request.url.endswith("/asr-config"):
            if request.method == "PUT":
                body = request.post_data_json
                if body == {"clear": True}:
                    asr.update(endpoint="", has_api_key=False, model="")
                    schedule["speech_tuning"] = False
                else:
                    assert body == {"endpoint": "https://asr.example.test/v1", "api_key": "test-key", "model": "sensevoice"}
                    asr.update(endpoint=body["endpoint"], has_api_key=True, model=body["model"])
            handler.fulfill(json=asr)
        elif request.url.endswith("/settings"):
            if request.method == "PATCH":
                assert set(request.post_data_json) in ({"enabled", "generate_at"}, {"speech_tuning"})
                if reject_tuning and "speech_tuning" in request.post_data_json:
                    handler.fulfill(json={"error": "保存失败"})
                    return
                schedule.update(request.post_data_json)
            handler.fulfill(json={"settings": schedule, "timezone": "Asia/Shanghai",
                                  "latest_digest_day": "2026-12-22",
                                  "generate_at": schedule["generate_at"]})
        elif request.url.endswith("/today"):
            if request.method == "POST":
                assert request.post_data_json == {"digest_date": "2026-12-22"}
                today.append(request.url)
            handler.fulfill(json={"digest_date": "2026-12-22", "today": {
                "state": "queued" if len(today) < 3 else "ai_paused", "revision": len(today),
                "can_preview": len(today) == 3,
                "speech_review": {"replaced": 2, "shortened": 1, "incomplete": True,
                                  "number_checks": [1.0, 2.25]} if len(today) == 3 else None}})
        elif request.url.endswith("/episodes/2026-12-22/audio"):
            playback.append(request.url)
            handler.fulfill(body=episode_bytes.getvalue(), content_type="audio/wav")
        elif request.url.endswith("/tts-config"):
            if request.method == "PUT":
                voice_writes.append(request.post_data_json)
                voice.update(request.post_data_json)
                voice.update(has_authorization=True, available=True)
            handler.fulfill(json={key: value for key, value in voice.items()
                                  if key not in ("authorization", "password")})
        elif request.url.endswith("/distribution"):
            if request.method == "PUT":
                release_writes.append(request.post_data_json)
                release.update({key: request.post_data_json[key] for key in release if key in request.post_data_json})
            effective_email = "admin@example.test" if release["use_admin_email"] else release["owner_email"]
            feed_origin = release["public_origin"] or "https://news.example.test"
            handler.fulfill(json={"settings": release, "feed_url": f"{feed_origin}/podcast/feed.xml",
                                  "has_credentials": bool(release_writes), "ready": bool(release_writes),
                                  "effective_owner_email": effective_email, "feed_sync": {"state": "pending"}})
        elif request.url.endswith("/distribution/test"):
            assert request.method == "POST" and not request.post_data
            release_tests.append(request.url)
            handler.fulfill(json={"ok": True, "public_verified": True})
        elif request.url.endswith("/test"):
            assert request.method == "POST"
            test_requests.append(request.post_data_json)
            handler.fulfill(body=wave_bytes.getvalue(), content_type="audio/wav")
        else:
            episodes.append(request.url)
            handler.fulfill(json={})

    context.route("**/admin/podcast/**", route)
    reading_requests = []

    def reading_config(handler):
        reading_requests.append(handler.request.method)
        handler.fulfill(json={**DEFAULT_CONFIG, "voice": "zf_001", "speed": 1.1, "available": True})

    context.route("**/admin/tts-config", reading_config)
    try:
        page.evaluate("openAdminSettings()")
        page.locator("[data-admin-tab=ai]").click()
        page.get_by_role("button", name="Podcast", exact=True).click()
        schedule_time = page.locator("#adminTabPodcast").get_by_label("每日生成时间")
        expect(schedule_time).to_have_value("08:15")
        expect(page.get_by_label("启用 Podcast")).to_be_visible()
        expect(page.get_by_label("日报日期")).to_have_count(0)
        expect(page.get_by_role("button", name="生成试播")).to_have_count(0)
        expect(page.get_by_role("heading", name="Podcast 语音设置")).to_be_visible()
        expect(page.locator("#podcastTtsEndpoint")).to_be_visible()
        expect(page.locator("#podcastTtsEndpoint").locator("xpath=ancestor::details")).to_have_count(0)
        screenshot_dir = Path(os.environ.get("RAYNEWS_QA_SCREENSHOT_DIR", str(tmp_path)))
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshot_dir / f"podcast-menu-{width}.png"), animations="disabled")

        schedule_time.fill("09:05")
        page.get_by_label("启用 Podcast").check()
        page.get_by_role("button", name="保存定时设置").click()
        expect(page.locator("#podcastScheduleStatus")).to_have_text("定时设置已保存。")
        assert schedule == {"enabled": True, "generate_at": "09:05"}

        tuning = page.get_by_role("checkbox", name="语音识别调优")
        expect(tuning).not_to_be_checked()
        expect(page.locator("#adminTabPodcast .podcast-config-section").last).to_have_id("podcastAsrForm")
        endpoint = page.locator("#podcastAsrEndpoint")
        key = page.locator("#podcastAsrKey")
        endpoint.fill("https://asr.example.test/v1")
        key.fill("test-key")
        model = page.locator("#podcastAsrModel")
        expect(model).to_have_value("")
        page.locator("#podcastAsrForm").get_by_role("button", name="获取模型列表").click()
        page.locator("#podcastAsrChoices").select_option("sensevoice")
        expect(model).to_have_value("sensevoice")
        test_asr = page.get_by_role("button", name="测试 ASR")
        expect(test_asr).to_be_disabled()
        expect(tuning).to_be_disabled()
        page.get_by_role("button", name="保存识别设置").click()
        expect(key).to_have_value("")
        expect(key).to_have_attribute("placeholder", "已保存，留空保留")
        test_asr.click()
        expect(page.locator("#podcastAsrStatus")).to_contain_text("12 个时间戳")
        expect(tuning).not_to_be_checked()
        tuning.check()
        expect(page.locator("#podcastSpeechStatus")).to_contain_text("已开启")
        assert schedule["speech_tuning"] is True
        tuning.uncheck()
        expect(page.locator("#podcastSpeechStatus")).to_contain_text("已关闭")
        assert schedule == {"enabled": True, "generate_at": "09:05", "speech_tuning": False}
        reject_tuning = True
        tuning.check()
        expect(page.locator("#podcastSpeechStatus")).to_contain_text("保存失败")
        expect(tuning).not_to_be_checked()
        expect(tuning).to_be_enabled()
        reject_tuning = False
        tuning.check()
        expect(page.locator("#podcastSpeechStatus")).to_contain_text("已开启")
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#podcastAsrReset").click()
        expect(endpoint).to_have_value("")
        expect(model).to_have_value("")
        expect(tuning).not_to_be_checked()
        expect(tuning).to_be_disabled()
        expect(test_asr).to_be_disabled()

        expect(page.locator("#podcastTtsModel")).to_have_value("kokoro")
        page.locator("#podcastTtsEndpoint").fill("https://podcast-tts.example.test/v1")
        page.locator("#podcastTtsAuthType").select_option("authorization")
        page.locator("#podcastTtsAuthorization").fill("Bearer test-token")
        page.locator("#podcastTtsVoice").fill("zf_001(0.7)+zf_022(0.3)")
        page.locator("#podcastTtsLang").fill("a")
        page.locator("#podcastTtsSynthesisSpeed").fill("1.23")
        assert page.locator("#podcastTtsSynthesisSpeed").evaluate("el => el.checkValidity()")
        page.locator("#podcastTtsVolumeMultiplier").fill("0.8")
        page.locator("#podcastTtsStream").uncheck()
        page.locator("#podcastTtsReturnDownloadLink").check()
        page.locator("#podcastTtsInputs .tts-normalization summary").click()
        page.locator("#podcastTtsNormalizationDefault").uncheck()
        page.locator("#podcastTtsUnitNormalization").check()
        page.locator("#podcastTtsModel").fill("custom-voice")
        expect(page.locator("#podcastTtsCompatibility")).to_be_visible()
        page.locator("#podcastTtsTest").click()
        expect(page.locator("#podcastTtsStatus")).to_have_text("测试成功。")
        assert not voice_writes and test_requests[0]["model"] == "custom-voice"
        assert test_requests[0]["authorization"] == "Bearer test-token"
        assert test_requests[0]["speed"] == 1.23
        page.locator("#podcastTtsModel").fill("kokoro")
        expect(page.locator("#podcastTtsCompatibility")).to_be_hidden()
        page.get_by_role("button", name="保存语音设置").click()
        expect(page.locator("#podcastTtsStatus")).to_have_text("Podcast 语音设置已保存。")
        expect(page.locator("#podcastTtsAuthorization")).to_have_value("")
        assert voice_writes[0]["voice"] == "zf_001(0.7)+zf_022(0.3)"
        assert voice_writes[0]["model"] == "kokoro" and voice_writes[0]["lang_code"] == "a"
        assert voice_writes[0]["speed"] == 1.23 and voice_writes[0]["volume_multiplier"] == 0.8
        assert voice_writes[0]["return_download_link"] and voice_writes[0]["download_format"] == "mp3"
        assert voice_writes[0]["normalization_options"]["unit_normalization"] is True
        assert not voice_writes[0]["stream"] and "enabled" not in voice_writes[0]
        assert not reading_requests

        page.get_by_role("button", name="测试", exact=True).click()
        expect(page.locator("#podcastTtsStatus")).to_have_text("测试成功。")
        expect(page.locator("#podcastTtsTestAudio")).to_be_visible()
        assert page.locator("#podcastTtsTestAudio").get_attribute("src").startswith("blob:")
        page.wait_for_function("document.getElementById('podcastTtsTestAudio').duration === 1")
        assert test_requests[0]["endpoint"] == "https://podcast-tts.example.test/v1"

        expect(page.get_by_label("节目 RSS 地址")).to_have_value("https://news.example.test/podcast/feed.xml")
        expect(page.get_by_label("使用 RAYNEWS_ADMIN_EMAIL")).to_be_checked()
        expect(page.get_by_label("RSS 认领邮箱")).to_be_disabled()
        page.get_by_label("使用 RAYNEWS_ADMIN_EMAIL").uncheck()
        page.get_by_label("公开封面地址").fill("https://news.example.test/cover.png")
        page.get_by_label("RSS 认领邮箱").fill("podcast@example.test")
        page.get_by_label("R2 S3 API 地址").fill("https://" + "a" * 32 + ".r2.cloudflarestorage.com")
        page.get_by_label("R2 存储桶").fill("example-podcast")
        page.get_by_label("R2 公开域名").fill("https://audio.example.test")
        page.get_by_label("Access Key ID", exact=True).fill("test-r2-key")
        page.get_by_label("Secret Access Key", exact=True).fill("test-r2-secret")
        page.get_by_role("button", name="保存发布设置").click()
        expect(page.locator("#podcastDistributionStatus")).to_have_text("发布设置已保存。新节目会自动发布到 RSS。")
        expect(page.get_by_label("节目 RSS 地址")).to_have_value("https://audio.example.test/podcast/feed.xml")
        expect(page.get_by_label("节目 RSS 地址")).to_have_attribute("readonly", "")
        expect(page.locator("#podcastDistributionLatest")).to_have_text("R2 RSS 等待首集发布或同步。")
        assert release_writes[0]["secret_access_key"] == "test-r2-secret"
        expect(page.get_by_label("Secret Access Key", exact=True)).to_have_value("")
        page.get_by_label("使用 RAYNEWS_ADMIN_EMAIL").check()
        expect(page.get_by_label("RSS 认领邮箱")).to_be_disabled()
        page.get_by_role("button", name="保存发布设置").click()
        expect(page.locator("#podcastEffectiveEmail")).to_have_text("公开邮箱 admin@example.test")
        assert release_writes[-1]["use_admin_email"] is True
        assert "owner_email" not in release_writes[-1]
        page.get_by_role("button", name="测试 R2", exact=True).click()
        expect(page.locator("#podcastDistributionStatus")).to_have_text("R2 上传、读取和公开域名验证通过，测试文件已清理。")
        assert len(release_tests) == 1
        page.get_by_role("button", name="语音阅读", exact=True).click()
        expect(page.locator("#ttsVoice")).to_have_value("zf_001")
        expect(page.locator("#podcastTtsTestAudio")).to_be_hidden()
        assert reading_requests == ["GET"]
        page.get_by_role("button", name="Podcast", exact=True).click()
        expect(schedule_time).to_have_value("09:05")
        expect(page.get_by_label("启用 Podcast")).to_be_checked()
        expect(page.locator("#podcastTtsVoice")).to_have_value("zf_001(0.7)+zf_022(0.3)")
        expect(page.locator("#podcastTtsLang")).to_have_value("a")
        expect(page.get_by_label("R2 S3 API 地址")).to_have_value("https://" + "a" * 32 + ".r2.cloudflarestorage.com")
        expect(page.get_by_label("R2 存储桶")).to_have_value("example-podcast")
        expect(page.get_by_label("R2 公开域名")).to_have_value("https://audio.example.test")
        expect(page.get_by_label("公开封面地址")).to_have_value("https://news.example.test/cover.png")
        expect(page.get_by_label("使用 RAYNEWS_ADMIN_EMAIL")).to_be_checked()
        expect(page.get_by_label("Secret Access Key", exact=True)).to_have_attribute("placeholder", "已配置，留空保持")
        expect(page.get_by_label("Secret Access Key", exact=True)).to_have_value("")
        page.get_by_role("button", name="生成今日节目", exact=True).click()
        expect(page.locator("#podcastTodayStatus")).to_contain_text("第 1 版 · 已排队")
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.get_by_role("button", name="重新生成今日节目").click()
        assert len(today) == 1
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="重新生成今日节目").click()
        expect(page.locator("#podcastTodayStatus")).to_contain_text("第 2 版 · 已排队")
        expect(page.locator("#podcastSpeechReview")).to_be_hidden()
        assert len(today) == 2
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="重新生成今日节目").click()
        expect(page.locator("#podcastGenerateToday")).to_be_disabled()
        page.get_by_role("button", name="试听本期").click()
        expect(page.locator("#podcastTodayAudio")).to_be_visible()
        expect(page.locator("#podcastSpeechReview")).to_contain_text("采用重读 2 段 · 缩短静音 1 处 · 部分片段未能复核")
        page.get_by_role("button", name="试听数字 00:02").click()
        assert page.locator("#podcastTodayAudio").evaluate("player => player.currentTime") >= 2.2
        assert len(playback) == 1
        page.evaluate("window.RayNewsTTS.stopPodcastTest()")
        page.get_by_role("button", name="试听数字 00:01").click()
        expect(page.locator("#podcastTodayAudio")).to_be_visible()
        page.wait_for_function("document.getElementById('podcastTodayAudio').currentTime >= 1")
        assert len(playback) == 2
        page.evaluate("displayPodcastToday('2026-12-22', {state:'queued', revision:4})")
        expect(page.locator("#podcastSpeechReview")).to_be_hidden()
        expect(page.locator("#podcastTodayAudio")).to_be_hidden()
        assert not episodes and not errors and not logs
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        context.close()
