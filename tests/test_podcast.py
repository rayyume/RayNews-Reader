"""Podcast queue, real MP3 assembly, playback and feed contracts."""

from collections import Counter
from datetime import datetime
import json
import shutil
import subprocess
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from flask import Flask
import pytest

import auth
import models
import podcast_audio
import podcast_storage
from podcast_audio import AudioError, PodcastAudio, inspect_audio
from podcast_jobs import DEFAULT_SETTINGS, PodcastJobs, R2_RELEASE_RETRY_SECONDS
from podcast_preparation import prepare_spoken, speech_chunks
from podcast_feed import ATOM, ITUNES
from podcast_routes import register_podcast_routes
from podcast_script import BRAND_LINE, BRAND_SPOKEN, ENGLISH_SIGNOFF, OUTRO, compose, queues, selection, validate_script
from requests import Response


DAY = "2026-12-22"
NOW = int(datetime(2026, 12, 23, 7, 15, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


def digest(amount=55):
    return {
        "generation_id": "digest-version-1", "version": 1, "digest_date": DAY,
        "categories": {"News": "政经", "Tech": "科技", "Biz": "商业", "Info": "其他"},
        "events": [{
            "event_id": f"article-{i}", "headline": f"示例选题{i}", "summary": "研判和项目进展以公布的资料为准。",
            "primary_category": ("News", "Tech", "Biz")[i % 3], "position": i, "score": 75 - i / 3,
            "facts": [], "sources": [{"media": "示例报", "url": f"https://example.test/{i}"}],
        } for i in range(1, amount + 1)]
    }


@pytest.fixture(scope="module")
def real_mp3(tmp_path_factory):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("需要 FFmpeg/FFprobe")
    folder = tmp_path_factory.mktemp("podcast-audio")

    def make(name, seconds, source="anullsrc=r=24000:cl=mono"):
        path = folder / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source,
                        "-t", str(seconds), "-codec:a", "libmp3lame", str(path)], check=True)
        return path

    return {"episode": make("episode.mp3", 930), "short": make("short.mp3", 2, "sine=f=800:r=24000"),
            "music": make("music.mp3", 1, "sine=f=440:r=24000")}


class FakeText:
    def chat(self, _messages, **_kwargs):
        return json.dumps({"items": []})


def test_tts_preparation_expands_numbers_by_context_and_preserves_names():
    prepared = prepare_spoken(
        "截至 2026-12-22 07:05，OpenAI 发布 GPT-6.2，支持 v6.3.0（API/R&D）。"
        "预计增长15–20%，平均值2.75%，成交额US$1,234.56万，港元金额HK$23.2万，车速120km/h。",
        {"API": "程序接口"},
    )
    assert "二零二六年十二月二十二日七点零五分" in prepared
    assert "Open A I 发布 G P T 六点二" in prepared
    assert "六点三点零，程序接口和研发" in prepared
    assert "百分之十五到百分之二十" in prepared and "百分之二点七五" in prepared
    assert "一千二百三十四点五六万美元" in prepared
    assert "二十三点二万港元" in prepared and "一百二十公里每小时" in prepared
    assert not any(char.isdecimal() for char in prepared)
    assert prepare_spoken("比分3:1，编号007，人民币金额20001元。") == "比分三比一，编号零零七，人民币金额二万零一元。"
    assert prepare_spoken("比例1/3，电价5元/千瓦时，估值US$2.5–3亿。") == (
        "比例三分之一，电价每千瓦时五元，估值二点五亿美元到三亿美元。"
    )


def test_tts_chunks_keep_complete_sentences_and_use_clause_boundaries_for_long_ones():
    sentence = "这是一段应该完整播出的内容。"
    chunks = speech_chunks(sentence * 9, maximum=50)
    assert len(chunks) > 1 and all(chunk.endswith("。") and len(chunk) <= 50 for chunk in chunks)
    assert "".join(chunks) == sentence * 9
    clause = "一段内容有停顿，"
    split = speech_chunks(clause * 8 + "最后是结尾。", maximum=28)
    assert all(piece.endswith(("，", "。")) for piece in split)
    assert "".join(split) == clause * 8 + "最后是结尾。"


def test_selection_preserves_section_rank_and_validates_podcast_facts():
    snapshot = digest()
    config = {**DEFAULT_SETTINGS, "category_map": {"Biz": "Tech"}, "section_order": ["Tech", "News"]}
    grouped = queues(snapshot, config)
    assert list(grouped) == ["Tech", "News"]
    fast, _ = selection(grouped, config, 8)
    slow, _ = selection(grouped, config, 3)
    assert sum(fast.values()) > sum(slow.values())
    assert grouped["Tech"]["events"][0]["score"] > grouped["Tech"]["events"][-1]["score"]
    event = grouped["Tech"]["events"][0]
    event["facts"] = [{"key": "f1", "display": "八亿元", "kind": "number", "value": "800000000",
                       "unit": "元", "status": "reported"}]
    key = event["event_id"]
    candidates = [{"event_id": key, "section": "Tech"}]
    bad = [{"event_id": "unknown", "section": "Tech", "text": "相关项目需要更多时间调查。"},
           {"event_id": key, "section": "Biz", "text": "项目的相关投资规模为{f1}。"},
           {"event_id": key, "section": "Tech", "text": "项目的相关投资规模为九亿元。"},
           {"event_id": key, "section": "Tech", "text": "项目的相关投资规模为{f9}。"}]
    assert validate_script(bad, candidates, grouped) == {}
    assert validate_script(bad + [{"event_id": key, "section": "Tech", "text": "项目的相关投资规模为{f1}。"}],
                           candidates, grouped) == {key: "项目的相关投资规模为{f1}。"}


def test_broadcast_template_and_pronunciation_preserve_mandarin_narration():
    data = digest(3)
    data["categories"]["Biz"] = "商业聚焦"
    ordered = queues(data, DEFAULT_SETTINGS)
    counts = {key: len(section["events"]) for key, section in ordered.items()}
    key = ordered["News"]["events"][0]["event_id"]
    result = validate_script([
        {"event_id": key, "section": "News", "text": "根据日报，项目已经开放。"},
    ], [{"event_id": key, "section": "News"}], ordered)
    assert not result
    result = validate_script([
        {"event_id": key, "section": "News", "text": "据《人民日报》报道，项目已经开放。"},
    ], [{"event_id": key, "section": "News"}], ordered)
    assert result[key].startswith("据《人民日报》报道")
    ordered["News"]["events"][0]["summary"] = "日报称，签约手续已经办妥。"
    publication_day = datetime.fromtimestamp(NOW, ZoneInfo("Asia/Shanghai")).date()
    segments, _ = compose(ordered, counts, {key: "据日报，读者可以看到另一段话。"}, publication_day, {})
    assert segments[0]["text"] == BRAND_LINE and segments[0]["spoken"] == BRAND_SPOKEN
    assert "RayNews" not in segments[1]["text"]
    assert prepare_spoken("这里是 raynews。") == "这里是 Ray，News。"
    assert "一起回顾全球新闻，看看过去一天发生了什么" in segments[1]["text"]
    section_lines = [s["text"] for s in segments if s.get("chapter")]
    assert section_lines == ["首先来看政经。", "接下来，关注科技。", "最后，来看商业新闻。"]
    assert any(s["text"] == "签约手续已经办妥。" for s in segments)
    assert segments[-1]["text"] == OUTRO and OUTRO.endswith(ENGLISH_SIGNOFF)
    intro_parts = podcast_audio._speech_parts(segments[1])
    assert intro_parts[0].endswith("周三。")
    assert intro_parts[1].startswith("接下来，")
    outro_parts = podcast_audio._speech_parts(segments[-1])
    assert outro_parts[-1] == "Bye bye!"


def test_brand_and_news_share_tts_profile_and_gaps_match_requested_duration(tmp_path, monkeypatch, real_mp3):
    used = []
    voiced = tmp_path / "with-silence.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(real_mp3["short"]), "-af",
                    "adelay=200,apad=pad_dur=0.3", str(voiced)], check=True)

    def synthesize(config, text, path):
        used.append((config["lang_code"], config["voice"], config["speed"], text))
        shutil.copyfile(voiced, path)

    monkeypatch.setattr(podcast_audio, "synthesize", synthesize)
    audio = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"model": "kokoro", "lang_code": "z", "voice": "zf_001", "speed": 1.3})
    segments = [
        {"key": "brand", "spoken": BRAND_SPOKEN},
        {"key": "article-1", "spoken": "今天来看第一条。"},
        {"key": "article-2", "spoken": "现在来看第二条。"},
        {"key": "section-1", "spoken": "接下来，关注科技。", "chapter": "科技"},
    ]
    folder = tmp_path / "segments"
    paths = audio.segments(folder, segments, lambda *_: None)
    assert {call[:3] for call in used} == {("a", "zf_001", 1.3), ("z", "zf_001", 1.3)}
    assert [text for lang, _, _, text in used if lang == "a"] == [BRAND_SPOKEN]
    assert {call[3] for call in used} == {s["spoken"] for s in segments}
    final = tmp_path / "episode.mp3"
    actual = audio.assemble(folder, final, segments, paths)
    assert actual["speech_gaps"]["article-1"]["speech_gap_seconds"] == 1.5
    assert actual["speech_gaps"]["article-2"]["speech_gap_seconds"] == 3
    extra = actual["segments"]["article-1"] - actual["speech_seconds"]["article-1"]
    assert .98 < extra < 1.05  # Deduct the silence supplied by Kokoro.

    asset = tmp_path / "assets" / "brand.mp3"
    asset.parent.mkdir()
    shutil.copyfile(real_mp3["short"], asset)
    custom = PodcastAudio(tmp_path, {**DEFAULT_SETTINGS, "assets": {"brand": asset.name}}, {})
    used.clear()
    assert custom.segments(folder, segments[:1], lambda *_: None)["brand"][0].name.startswith("brand-")
    assert not used


def test_intro_and_outro_keep_measured_phrase_gaps(tmp_path, monkeypatch, real_mp3):
    voiced = tmp_path / "phrase.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(real_mp3["short"]), "-af",
                    "adelay=160,apad=pad_dur=0.24", str(voiced)], check=True)

    languages = {}

    def synthesize(config, text, path):
        languages[text] = config["lang_code"]
        shutil.copyfile(voiced, path)

    monkeypatch.setattr(podcast_audio, "synthesize", synthesize)
    sample = [
        {"key": "intro", "spoken": "今天是星期三。接下来，一起回顾全球新闻。"},
        {"key": "outro", "spoken": "感谢收听。我们明天见。Bye bye!"},
    ]
    voice = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"model": "kokoro", "lang_code": "z", "speed": 1.2})
    folder = tmp_path / "segments"
    paths = voice.segments(folder, sample, lambda *_: None)
    assert [len(paths[key]) for key in ("intro", "outro")] == [2, 2]
    assert languages.pop(ENGLISH_SIGNOFF) == "a" and set(languages.values()) == {"z"}
    output = voice.assemble(folder, tmp_path / "episode.mp3", sample, paths)
    assert output["phrase_gaps"] == {"intro": [0.8], "outro": [0.65]}


def test_short_audio_uses_measured_speed_to_add_enough_ranked_backfill():
    snapshot = digest()
    grouped = queues(snapshot, DEFAULT_SETTINGS)
    count = {key: 5 for key in grouped}
    all_events = [event for group in grouped.values() for event in group["events"]]
    estimated = {event["event_id"]: 50 for event in all_events}
    speech = {event["event_id"]: 25 for key, group in grouped.items() for event in group["events"][:count[key]]}
    assert PodcastJobs._adjust(grouped, count, DEFAULT_SETTINGS, estimated, {"duration": 420, "segments": speech},
                               set(), {})
    assert sum(count.values()) == 41


def test_real_segments_reuse_success_and_mix_a_short_background_track(tmp_path, monkeypatch, real_mp3):
    calls = Counter()
    def synthesize(_config, text, path, **_kwargs):
        calls[text] += 1
        if text == "失败测试。" and calls[text] <= 2:
            raise AudioError("mock failure")
        shutil.copyfile(real_mp3["short"], path)

    monkeypatch.setattr(podcast_audio, "synthesize", synthesize)
    bed = tmp_path / "assets" / "background" / "晨光.mp3"
    bed.parent.mkdir(parents=True)
    shutil.copyfile(real_mp3["music"], bed)
    (bed.parent / ".ignored.mp3").touch()
    (bed.parent / "notes.txt").touch()
    assert podcast_audio.choose_background(tmp_path) == bed.name
    jobs = [{"key": "intro", "spoken": "成功测试。"}, {"key": "news", "spoken": "失败测试。", "chapter": "科技"}]
    folder = tmp_path / "segments"
    progress = {}
    recorder = lambda key, files: progress.update({key: files})
    first = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"voice": "a"})
    with pytest.raises(AudioError):
        first.segments(folder, jobs, recorder)
    assert "intro" in progress and "news" not in progress
    restarted = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"voice": "a"})
    paths = restarted.segments(folder, jobs, recorder)
    assert calls == {"成功测试。": 1, "失败测试。": 3}
    final = tmp_path / "mix.mp3"
    mixed = restarted.assemble(folder, final, jobs, paths, background=bed.name)
    assert 9.7 < mixed["duration"] < 10.2
    assert mixed["chapters"][0]["title"] == "科技"
    assert mixed["chapters"][0]["start_seconds"] > 4.5
    bed_inputs = ("-i", final)
    assert podcast_audio._mean_db(bed_inputs, seconds=1.8) > -45
    assert mixed["mix"]["speech_dbfs"] < -10
    assert abs(mixed["mix"]["music_gap_dbfs"] - mixed["mix"]["speech_dbfs"]) < .2
    assert mixed["mix"]["music_gap_dbfs"] - mixed["mix"]["music_under_speech_dbfs"] > 17
    isolated = tmp_path / "background-band.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(final), "-af", "bandpass=f=440:width_type=h:w=28",
                    str(isolated)], check=True)
    gap_db = podcast_audio._mean_db(("-ss", "0.9", "-i", isolated), seconds=.8)
    ducked_db = podcast_audio._mean_db(("-ss", "2.8", "-i", isolated), seconds=.8)
    assert gap_db - ducked_db > 10
    assert mixed["mix"]["intro_seconds"] == podcast_audio.MUSIC_LEAD
    assert -17 <= mixed["loudness"]["integrated_lufs"] <= -15
    assert mixed["loudness"]["true_peak_dbtp"] <= -1
    assert inspect_audio(final, decode=True)["duration"] == mixed["duration"]
    with pytest.raises(AudioError, match="找不到"):
        restarted.assemble(folder, final, jobs, paths, background="missing.mp3")


def test_scheduler_waits_for_expected_digest_and_expires_without_using_an_older_one(tmp_path, monkeypatch):
    now = [NOW]
    looked_up = []
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda day: looked_up.append(day),
                        lambda _: FakeText(), lambda: {}, clock=lambda: now[0])
    queue.settings({"enabled": False, "generate_at": "07:00", "wait_minutes": 30})
    monkeypatch.setenv("PODCAST_GENERATE_AT", "07:30")
    queue.tick()
    assert queue.list() == []
    queue.settings({"enabled": True, "generate_at": "07:16"}, partial=True)
    queue.tick()
    assert queue.list() == []
    now[0] += 60
    queue.tick()
    assert queue.get(DAY)["state"] == "waiting" and looked_up == [DAY]
    now[0] += 30 * 60
    queue.tick()
    assert queue.get(DAY)["state"] == "failed" and looked_up == [DAY, DAY]
    assert len(queue.list()) == 1


def test_private_preview_release_rss_range_and_revision(tmp_path, monkeypatch, real_mp3):
    monkeypatch.setenv("RAYNEWS_ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setenv("RAYNEWS_PUBLIC_URL", "https://podcast.example.test")
    monkeypatch.setattr(auth, "SECRET_KEY", "local-test-secret-podcast-1234567890")
    monkeypatch.setattr(models, "get_user", lambda uid: {"role": "admin" if uid == 1 else "user", "token_version": 0})
    monkeypatch.setattr(models, "record_access", lambda _: None)
    visits = []
    background = tmp_path / "assets" / "background" / "theme.mp3"
    background.parent.mkdir(parents=True)
    background.touch()
    snapshot = digest()
    snapshot["categories"]["Biz"] = "市场与商业"
    snapshot["events"][0]["headline"] = "多家企业公布芯片投资计划"
    snapshot["events"][1]["headline"] = "大韩航空完成对韩亚航空的合并"
    snapshot["events"][2]["headline"] = "区域贸易协定进入审议阶段"
    snapshot["events"][3].update(headline="全球航天企业公布新的发射计划", score=90)
    snapshot["events"][4]["headline"] = "亚洲多家航空公司调整国际航线"
    snapshot["events"][-1]["headline"] = "开源数据库新增向量检索功能"
    summaries = {
        "article-55": "开源库增向量检索",
        "article-1": "企业公布芯片投资",
        "article-2": "大韩航空完成合并",
        "article-3": "区域贸易协定待审",
        "article-4": "航企公布发射计划",
        "article-5": "亚洲多家航空公司调整国际航线",
        "article-unknown": "无关短语",
    }
    script_text = "多家企业公布了芯片投资安排。"
    calls = []

    class EpisodeText:
        def chat(self, messages, **_kwargs):
            payload = json.loads(messages[-1]["content"])
            calls.append(payload)
            story = next(item for item in payload["script_items"] if item["event_id"] == "article-1")
            return json.dumps({"description": summaries, "items": [
                {"event_id": story["event_id"], "section": story["section"], "text": script_text},
            ]})

    class RecordingAudio:
        voice_key = "same-voice"
        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 14

        def segments(self, _directory, segments, progress):
            for item in segments:
                progress(item["key"], ["segment.wav"])
            return {}

        def assemble(self, _directory, target, segments, _paths, *, background):
            visits.append(background)
            shutil.copyfile(real_mp3["episode"], target)
            return {**inspect_audio(target), "segments": {item["key"]: 30 for item in segments}}

    timezone = ZoneInfo("America/Los_Angeles")
    publication_time = datetime(2026, 12, 23, 20, tzinfo=timezone).timestamp()
    queue = PodcastJobs(tmp_path, lambda: timezone.key, lambda day: snapshot if day == DAY else None,
                        lambda _: EpisodeText(), lambda: {}, audio_class=RecordingAudio, clock=lambda: publication_time)
    app = Flask(__name__)
    register_podcast_routes(app, lambda: queue)
    client = app.test_client()
    admin = {"Authorization": "Bearer " + auth.create_token(1, "admin")}
    reader = {"Authorization": "Bearer " + auth.create_token(2, "user")}
    path = f"/admin/podcast/episodes/{DAY}"
    release_path = f"/podcast/audio/{DAY}/1.mp3"
    assert client.get("/admin/podcast/settings").status_code == 401
    assert client.get(path, headers=reader).status_code == 403
    assert client.put("/admin/podcast/settings", json=[], headers=admin).status_code == 400
    assert client.put("/admin/podcast/settings", headers=admin, json={
        "cover_url": "https://example.test/cover.png", "owner_email": "podcast@example.test",
    }).status_code == 200
    updated = client.patch("/admin/podcast/settings", headers=admin,
                           json={"background_volume": 17, "generate_at": "08:20"})
    assert updated.status_code == 200
    assert updated.json["settings"]["owner_email"] == "podcast@example.test"
    assert updated.json["settings"]["background_volume"] == 17
    assert updated.json["generate_at"] == "08:20"
    assert updated.json["latest_digest_day"] == DAY
    assert updated.json["feed_url"] == "https://podcast.example.test/podcast/feed.xml"
    assert client.patch("/admin/podcast/settings", headers=admin, json={"background_volume": 99}).status_code == 400
    assert client.patch("/admin/podcast/settings", headers=admin, json={"generate_at": "24:00"}).status_code == 400
    assert queue.settings()["background_volume"] == 17
    first = client.post(path, headers=admin, json={"action": "generate"})
    second = client.post(path, headers=admin, json={"action": "generate"})
    assert first.json["guid"] == second.json["guid"] and len(queue.list()) == 1
    assert client.post(path, headers=admin, json={"action": "publish"}).status_code == 409
    with queue.worker_lock() as locked:
        assert locked
        queue.tick()
    assert queue.get(DAY)["state"] == "queued"
    queue.tick()
    preview = client.get(path, headers=admin).json
    assert preview["state"] == "ready" and preview["audio"]["duration"] >= 900
    assert visits == ["theme.mp3"] and preview["background"] == "theme.mp3"
    assert "今天是2026年12月23日，星期三" in preview["transcript"]
    assert script_text in preview["transcript"]
    assert preview["title"] == "261223-RayNews全球每日新闻总结"
    date_line, politics, technology, business = preview["description"].split("\n\n")
    assert date_line == "2026年12月22日每日总结。"
    assert politics.startswith("【政经】\n区域贸易协定待审；")
    assert technology.startswith("【科技】\n航企公布发射计划；企业公布芯片投资；")
    assert technology.endswith("；开源库增向量检索。")
    assert business.startswith("【市场与商业】\n大韩航空完成合并；")
    assert business.endswith("；其余见当日日报。")
    assert "亚洲多家航空公司调整国际航线" not in business
    assert "无关短语" not in preview["description"]
    for paragraph in (politics, technology, business):
        assert all(0 < len(item) <= 10 for item in paragraph.split("\n")[1].rstrip("。").split("；"))
    assert len(calls) == 1
    sections = calls[0]["daily_digest_sections"]
    assert list(sections) == ["News", "Tech", "Biz"]
    for key, section in sections.items():
        events = sorted((event for event in snapshot["events"] if event["primary_category"] == key),
                        key=lambda event: (-event["score"], event["position"]))
        assert section["label"] == snapshot["categories"][key]
        assert list(section["headlines"].items()) == [(event["event_id"], event["headline"]) for event in events]
    assert "article-55" not in {item["event_id"] for item in calls[0]["script_items"]}
    assert preview["transcript"].endswith("Bye bye!")
    assert not ET.fromstring(client.get("/podcast/feed.xml").data).findall("./channel/item")
    assert client.get(release_path).status_code == 404
    assert client.get(path + "/audio").status_code == 401
    assert client.head(path + "/audio", headers=admin).headers["Content-Type"] == "audio/mpeg"

    assert client.post(path, headers=admin, json={"action": "publish"}).status_code == 200
    parsed = ET.fromstring(client.get("/podcast/feed.xml").data)
    assert parsed.findtext(f"./channel/{{{ITUNES}}}owner/{{{ITUNES}}}email") == "podcast@example.test"
    item = parsed.find("./channel/item")
    assert item.findtext("description") == preview["description"]
    assert item.findtext("guid") == first.json["guid"]
    assert item.find("enclosure").get("url") == "https://podcast.example.test" + release_path
    head = client.head(release_path)
    assert head.headers["Content-Length"] == item.find("enclosure").get("length")
    assert head.headers["Accept-Ranges"] == "bytes"
    partial = client.get(release_path, headers={"Range": "bytes=0-63"})
    assert partial.status_code == 206 and len(partial.data) == 64
    assert preview["show_notes"].find("https://example.test") != -1
    assert client.post(path, headers=admin, json={"action": "revise", "note": "更正节目说明"}).status_code == 202
    assert client.head(release_path).status_code == 200
    queue.tick()
    assert len(calls) == 2
    assert visits == ["theme.mp3", "theme.mp3"]
    assert client.post(path, headers=admin, json={"action": "publish"}).status_code == 200
    revised = ET.fromstring(client.get("/podcast/feed.xml").data).find("./channel/item")
    assert revised.findtext("guid") == item.findtext("guid")
    assert revised.find("enclosure").get("url").endswith("/2.mp3")
    assert revised.findtext("description") == item.findtext("description")
    assert "更正节目说明" in client.get(path, headers=admin).json["show_notes"]
    assert client.head(release_path).status_code == 200


def test_restart_between_assembly_commit_and_automatic_release(tmp_path, real_mp3):
    origin = "https://example.test"
    timezone = lambda: "Asia/Shanghai"
    config = {"enabled": True, "auto_publish": True, "cover_url": origin + "/cover.png"}
    queue = PodcastJobs(tmp_path, timezone, lambda _: None, lambda _: FakeText(), lambda: {}, clock=lambda: NOW)
    settings = queue.settings(config)
    episode = queue.enqueue(DAY, scheduled=True)
    folder = tmp_path / "episodes" / DAY
    folder.mkdir(parents=True)
    file = folder / "revision-1.mp3"
    shutil.copyfile(real_mp3["episode"], file)
    episode["draft"] = {
        "title": "261223-每日全球新闻总结", "transcript": "试听", "selected": [],
        "media": file.name, "audio": inspect_audio(file), "snapshot": digest(), "settings": settings,
    }
    queue._save(episode, "ready")
    restarted = PodcastJobs(tmp_path, timezone, lambda _: None, lambda _: FakeText(), lambda: {}, clock=lambda: NOW)
    restarted.tick(public_origin=origin)
    assert restarted.get(DAY)["state"] == "published"
    assert restarted.release(DAY, 1)["digest_snapshot"]["generation_id"] == "digest-version-1"


def test_automatic_r2_release_verifies_public_audio_before_removing_local_files(tmp_path, monkeypatch, real_mp3):
    site = "https://news.example.test"
    media_origin = "https://audio.example.test"
    endpoint = "https://" + "b" * 32 + ".r2.cloudflarestorage.com"
    monkeypatch.setenv("RAYNEWS_PUBLIC_URL", site)
    monkeypatch.setenv("RAYNEWS_ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setattr(auth, "SECRET_KEY", "local-test-secret-podcast-1234567890")
    monkeypatch.setattr(models, "get_user", lambda uid: {"role": "admin" if uid == 1 else "user", "token_version": 0})
    monkeypatch.setattr(models, "record_access", lambda _: None)

    class Audio:
        voice_key = "stub-podcast-voice"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 14

        def segments(self, folder, segments, progress):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "cached.wav").write_bytes(b"audio")
            for segment in segments:
                progress(segment["key"], ["cached.wav"])
            return {}

        def assemble(self, _folder, target, segments, _paths, **_kwargs):
            shutil.copyfile(real_mp3["episode"], target)
            return {**inspect_audio(target), "segments": dict.fromkeys((part["key"] for part in segments), 30)}

    current = [NOW]
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda day: digest() if day == DAY else None,
                        lambda _: FakeText(), lambda: {}, audio_class=Audio, clock=lambda: current[0])
    queue.settings({"enabled": True, "generate_at": "07:00"})
    app = Flask(__name__)
    register_podcast_routes(app, lambda: queue)
    client = app.test_client()
    admin = {"Authorization": "Bearer " + auth.create_token(1, "admin")}
    reader = {"Authorization": "Bearer " + auth.create_token(2, "user")}
    config_url = "/admin/podcast/distribution"
    feed = "/podcast/feed.xml"
    owner = f"./channel/{{{ITUNES}}}owner/{{{ITUNES}}}email"
    assert client.get(config_url, headers=reader).status_code == 403
    assert ET.fromstring(client.get(feed).data).findtext(owner) is None
    assert client.put(config_url, headers=admin, json={"endpoint": "https://other.example.test"}).status_code == 400
    saved = client.put(config_url, headers=admin, json={
        "endpoint": endpoint, "bucket": "example-podcast", "public_origin": media_origin,
        "access_key_id": "test-key", "secret_access_key": "test-secret",
        "cover_url": f"{site}/cover.png",
    })
    assert saved.status_code == 200
    assert saved.json["ready"] and saved.json["has_credentials"]
    assert saved.json["settings"]["use_admin_email"] is True
    assert saved.json["effective_owner_email"] == "admin@example.test"
    feed_key = "podcast/feed.xml"
    assert saved.json["feed_url"] == f"{media_origin}/{feed_key}"
    assert saved.json["feed_sync"]["state"] == "pending"
    for response in (saved, client.get(config_url, headers=admin), client.get("/admin/podcast/settings", headers=admin)):
        assert b"test-secret" not in response.data and b"test-key" not in response.data

    objects = {}
    uploaded = []
    reachable = [False]
    rss_reachable = [False]
    rss_uploads = []
    samples = real_mp3["episode"].read_bytes()

    class FakeBucket:
        def close(self):
            pass

        def put_object(self, Bucket, Key, Body, ContentLength, ContentType, CacheControl):
            assert Bucket == "example-podcast"
            if Key == feed_key:
                assert ContentType == "application/rss+xml; charset=utf-8"
                assert CacheControl == "no-store" and ContentLength == len(Body)
                rss_uploads.append(Body)
                objects[Key] = Body
                return
            assert ContentType == "audio/mpeg"
            assert "immutable" in CacheControl and ContentLength == len(samples)
            uploaded.append(Key)
            objects[Key] = Body.read()

    def r2_client(service, **kwargs):
        assert service == "s3" and kwargs["endpoint_url"] == endpoint
        assert kwargs["aws_access_key_id"] == "test-key" and kwargs["aws_secret_access_key"] == "test-secret"
        return FakeBucket()

    def public_audio(url, **kwargs):
        assert kwargs["max_redirects"] == 0
        assert url.startswith(media_origin)
        response = Response()
        local_file = tmp_path / "episodes" / DAY / "revision-1.mp3"
        if url.endswith("/" + feed_key) and rss_reachable[0]:
            response.status_code = 200
            response.headers["Content-Type"] = "application/rss+xml; charset=utf-8"
            response._content = objects[feed_key]
        elif not url.endswith("/" + feed_key) and reachable[0]:
            assert local_file.is_file() and kwargs["headers"]["Range"] == "bytes=0-63"
            response.status_code = 206
            response.headers.update({"Content-Type": "audio/mpeg", "Content-Range": f"bytes 0-63/{len(samples)}"})
            response._content = objects[url.removeprefix(media_origin + "/")][:64]
        else:
            response.status_code = 403
            response._content = b"forbidden"
        response._content_consumed = True
        return response

    monkeypatch.setattr(podcast_storage.boto3, "client", r2_client)
    monkeypatch.setattr(podcast_storage, "safe_get", public_audio)

    queue.tick(public_origin=site)
    assert queue.get(DAY)["state"] == "ready"
    assert "公开地址校验失败" in client.get(config_url, headers=admin).json["latest"]["error"]
    local_file = tmp_path / "episodes" / DAY / "revision-1.mp3"
    segments = tmp_path / "segments" / DAY
    assert local_file.is_file() and segments.is_dir()
    assert ET.fromstring(client.get(feed).data).find("./channel/item") is None
    assert len(uploaded) == 1
    queue.tick(public_origin=site)
    assert len(uploaded) == 1

    reachable[0] = True
    current[0] += R2_RELEASE_RETRY_SECONDS
    queue = PodcastJobs(tmp_path, queue.settings_timezone, queue.read_digest, queue.ai_service,
                        queue.tts_config, audio_class=Audio, clock=lambda: current[0])
    queue.tick(public_origin=site)
    assert queue.get(DAY)["state"] == "published"
    assert local_file.is_file() and segments.is_dir()
    assert client.get(config_url, headers=admin).json["feed_sync"]["state"] == "retry"
    assert len(rss_uploads) == 1
    queue.tick(public_origin=site)
    assert len(rss_uploads) == 1
    current[0] += R2_RELEASE_RETRY_SECONDS
    rss_reachable[0] = True
    with monkeypatch.context() as cleanup_is_interrupted:
        cleanup_is_interrupted.setattr(queue, "_clean_uploaded_audio", lambda: None)
        queue.tick(public_origin=site)
    assert queue.get(DAY)["state"] == "published"
    assert local_file.is_file() and segments.is_dir()
    queue.tick(public_origin=site)
    assert not local_file.exists() and not segments.exists()
    assert len(uploaded) == 2 and len(objects) == 2 and uploaded[0] == uploaded[1]
    assert len(rss_uploads) == 2
    assert client.get(config_url, headers=admin).json["feed_sync"]["state"] == "synced"
    assert objects[uploaded[0]] == samples
    audio_url = f"{media_origin}/{uploaded[0]}"
    channel = ET.fromstring(client.get(feed).data).find("channel")
    assert channel.findtext(f"{{{ITUNES}}}owner/{{{ITUNES}}}email") == "admin@example.test"
    assert channel.find("item/enclosure").get("url") == audio_url
    remote = ET.fromstring(objects[feed_key]).find("channel")
    assert remote.find(f"{{{ATOM}}}link").get("href") == f"{media_origin}/{feed_key}"
    assert remote.find("item/enclosure").get("url") == audio_url
    description = remote.findtext("item/description")
    assert description.startswith("2026年12月22日每日总结。\n\n【政经】\n示例选题3；")
    assert "\n\n【科技】\n示例选题1；" in description
    assert "\n\n【商业】\n示例选题2；" in description
    published = client.get(f"/podcast/audio/{DAY}/1.mp3")
    assert published.status_code == 302 and published.location == audio_url
    assert client.get(f"/admin/podcast/episodes/{DAY}/audio", headers=admin).location == audio_url

    monkeypatch.setenv("RAYNEWS_ADMIN_EMAIL", "new-admin@example.test")
    queue.tick(public_origin=site)
    assert len(uploaded) == 2 and len(rss_uploads) == 3
    assert ET.fromstring(objects[feed_key]).findtext(owner) == "new-admin@example.test"

    updated = client.put(config_url, headers=admin, json={
        "public_origin": "https://another.example.test", "access_key_id": "", "secret_access_key": "",
    })
    assert updated.json["ready"] and updated.json["has_credentials"]
    assert ET.fromstring(client.get(feed).data).find("./channel/item/enclosure").get("url") == audio_url
    assert ET.fromstring(client.get(feed).data).findtext(owner) == "new-admin@example.test"
    monkeypatch.delenv("RAYNEWS_ADMIN_EMAIL")
    assert not client.get(config_url, headers=admin).json["ready"]
    assert ET.fromstring(client.get(feed).data).findtext(owner) is None
    manual = client.put(config_url, headers=admin, json={
        "use_admin_email": False, "owner_email": "podcast@example.test",
    })
    assert manual.json["ready"]
    assert ET.fromstring(client.get(feed).data).findtext(owner) == "podcast@example.test"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 FFmpeg")
def test_r2_probe_uses_saved_credentials_and_removes_only_its_own_object(tmp_path, monkeypatch):
    from io import BytesIO

    monkeypatch.setattr(auth, "SECRET_KEY", "local-test-secret-podcast-1234567890")
    monkeypatch.setattr(models, "get_user", lambda uid: {"role": "admin" if uid == 1 else "user", "token_version": 0})
    monkeypatch.setattr(models, "record_access", lambda _: None)
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: None, lambda _: None, lambda: {})
    app = Flask(__name__)
    register_podcast_routes(app, lambda: queue)
    client = app.test_client()
    admin = {"Authorization": "Bearer " + auth.create_token(1, "admin")}
    reader = {"Authorization": "Bearer " + auth.create_token(2, "user")}
    test_path = "/admin/podcast/distribution/test"
    assert client.post(test_path, headers=reader).status_code == 403
    assert client.post(test_path, headers=admin).status_code == 409
    config = {
        "endpoint": "https://" + "b" * 32 + ".r2.cloudflarestorage.com", "bucket": "example-podcast",
        "access_key_id": "test-key", "secret_access_key": "test-secret",
    }
    assert client.put("/admin/podcast/distribution", headers=admin, json=config).status_code == 200
    existing = {"podcast/previous-episode.mp3": b"existing"}
    objects = dict(existing)
    probe_paths = []

    class FakeBucket:
        def close(self):
            pass

        def put_object(self, Bucket, Key, Body, ContentType, CacheControl):
            assert Bucket == config["bucket"] and Key.startswith("podcast-test/")
            assert ContentType == "audio/mpeg" and CacheControl == "no-store"
            assert len(Body) > 64
            objects[Key] = Body
            probe_paths.append(Key)

        def get_object(self, Bucket, Key):
            return {"Body": BytesIO(objects[Key])}

        def delete_object(self, Bucket, Key):
            assert Key.startswith("podcast-test/")
            del objects[Key]

    def r2_client(_service, **kwargs):
        assert kwargs["endpoint_url"] == config["endpoint"]
        assert kwargs["aws_secret_access_key"] == config["secret_access_key"]
        return FakeBucket()

    public_requests = []
    public_ready = [False]

    def read_public(url, **_kwargs):
        public_requests.append(url)
        response = Response()
        response.status_code = 403
        response._content = b"denied"
        if public_ready[0]:
            audio = objects[url.removeprefix("https://audio.example.test/")]
            response.status_code = 206
            response._content = audio[:64]
            response.headers.update({"Content-Type": "audio/mpeg", "Content-Range": f"bytes 0-63/{len(audio)}"})
        response._content_consumed = True
        return response

    monkeypatch.setattr(podcast_storage.boto3, "client", r2_client)
    monkeypatch.setattr(podcast_storage, "safe_get", read_public)

    assert client.post(test_path, headers=admin).json == {"ok": True, "public_verified": False}
    assert objects == existing and not public_requests
    queue.distribution({"public_origin": "https://audio.example.test"})
    failure = client.post(test_path, headers=admin)
    assert failure.status_code == 409 and "公开地址校验失败" in failure.json["error"]
    assert objects == existing and len(public_requests) == 1
    public_ready[0] = True
    assert client.post(test_path, headers=admin).json == {"ok": True, "public_verified": True}
    assert objects == existing and len(set(probe_paths)) == 3
    assert queue.list() == []
