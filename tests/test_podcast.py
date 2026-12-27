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
from podcast_jobs import DEFAULT_SETTINGS, PodcastError, PodcastJobs, R2_RELEASE_RETRY_SECONDS
from podcast_preparation import prepare_spoken, speech_chunks
from podcast_feed import ATOM, ITUNES
from podcast_routes import register_podcast_routes
from podcast_script import BRAND_LINE, BRAND_SPOKEN, INTRO_TRANSITION, OUTRO, compose, queues, selection, validate_script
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

    return {"episode": make("episode.mp3", 930), "long": make("long.mp3", 1202),
            "short": make("short.mp3", 2, "sine=f=800:r=24000"),
            "music": make("music.mp3", 1, "sine=f=440:r=24000")}


class FakeText:
    def chat(self, messages, **_kwargs):
        stories = json.loads(messages[-1]["content"])["script_items"]
        return json.dumps({"items": [{"event_id": row["event_id"], "section": row["section"],
                                      "text": "项目已经公布了最新进展。"} for row in stories]})


def test_tts_preparation_expands_numbers_by_context_and_preserves_names():
    prepared = prepare_spoken(
        "截至 2026-12-22 07:05，OpenAI 发布 GPT-6.2，支持 v6.3.0（API/R&D）。"
        "预计增长15–20%，平均值2.75%，成交额US$1,234.56万，港元金额HK$23.2万，车速120km/h。",
        {"API": "程序接口"},
    )
    assert "二零二六年十二月二十二日七点零五分" in prepared
    assert "OpenAI 发布 G P T 六点二" in prepared
    assert "六点三点零，程序接口和研发" in prepared
    assert "百分之十五到百分之二十" in prepared and "百分之二点七五" in prepared
    assert "一千二百三十四点五六万美元" in prepared
    assert "二十三点二万港元" in prepared and "一百二十公里每小时" in prepared
    assert not any(char.isdecimal() for char in prepared)
    assert prepare_spoken("比分3:1，编号007，人民币金额20001元。") == "比分三比一，编号零零七，人民币金额二万零一元。"
    assert prepare_spoken("比例1/3，电价5元/千瓦时，估值US$2.5–3亿。") == (
        "比例三分之一，电价每千瓦时五元，估值二点五亿美元到三亿美元。"
    )


def test_decimal_comparisons_break_after_the_baseline():
    assert prepare_spoken("预计达到3.2%，比2025年的2.8%略有回升。") == (
        "预计达到百分之三点二，与二零二五年的百分之二点八相比，略有回升。")
    assert prepare_spoken("较去年同期的-0.25%小幅上涨。") == "与去年同期的负百分之零点二五相比，小幅上涨。"
    assert prepare_spoken("从18.3%提升到22%以上。") == "从百分之十八点三，提升到百分之二十二以上。"
    assert prepare_spoken("由原来的1.75美元下调至1.05美元。") == "由原来的一点七五美元，下调至一点零五美元。"
    assert prepare_spoken("同比2.8%增长，环比3.5%下降。") == "同比百分之二点八增长，环比百分之三点五下降。"
    assert prepare_spoken("已从2.8%降至2.0%。") == "已从百分之二点八，降至百分之二点零。"


def test_large_decimal_amounts_keep_scale_and_currency():
    assert prepare_spoken("12.5 亿元，1.2 万亿美元。") == "十二亿五千万元，一万两千亿美元。"
    assert prepare_spoken("12.5亿元人民币，1.2万亿美元。") == "十二亿五千万元人民币，一万两千亿美元。"
    assert prepare_spoken("约2.8亿港元。") == "约二亿八千万港元。"
    assert prepare_spoken("0.5亿元，1.25亿美元，1.0亿欧元。") == "零点五亿元，一点二五亿美元，一点零亿欧元。"
    assert prepare_spoken("1.2亿元至2.8亿元。") == "一点二亿元至二点八亿元。"
    assert prepare_spoken("1.2万亿美元。", number_mode="native") == "一点二万亿美元。"


def test_decimal_groups_survive_request_boundaries():
    for phrase in ("负百分之二点八", "一点七五美元", "十八点三个百分点", "1.25吉瓦", "6.3.1"):
        for offset in range(1, len(phrase)):
            text = "甲" * (30 - offset) + phrase + "已经公布。"
            assert speech_chunks(text, maximum=30)[1].startswith(phrase)
    comparison = "目标是把毛利率从百分之十八点三，提升到百分之二十二以上。"
    assert speech_chunks("甲" * 40 + "，" + comparison, maximum=60)[-1] == comparison


def test_mandarin_dates_and_titles_keep_natural_phrase_boundaries():
    assert prepare_spoken("今天是2026年12月24日，星期四。") == "今天是二零二六年十二月二十四日，星期四。"
    assert prepare_spoken("《电力法》修订草案") == "电力法修订草案"
    assert prepare_spoken("2027财年") == "二零二七财年"
    assert prepare_spoken("第120届") == "第一百二十届"


def test_tts_chunks_keep_complete_sentences_and_use_clause_boundaries_for_long_ones():
    sentence = "这是一段应该完整播出的内容。"
    chunks = speech_chunks(sentence * 9, maximum=50)
    assert len(chunks) > 1 and all(chunk.endswith("。") and len(chunk) <= 50 for chunk in chunks)
    assert "".join(chunks) == sentence * 9
    clause = "一段内容有停顿，"
    split = speech_chunks(clause * 8 + "最后是结尾。", maximum=28)
    assert all(piece.endswith(("，", "。")) for piece in split)
    assert "".join(split) == clause * 8 + "最后是结尾。"
    for phrase in ("二零二七财年", "一点一五万亿美元", "G P T"):
        text = "甲" * 58 + phrase + "已经公布。"
        assert speech_chunks(text, maximum=60)[1].startswith(phrase)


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
    assert segments[1]["text"].endswith("接下来一起回顾过去二十四小时全球新闻资讯，听听过去一天发生了什么。")
    section_lines = [s["text"] for s in segments if s.get("chapter")]
    assert section_lines == ["首先来看政经。", "接下来，关注科技。", "最后，来看商业新闻。"]
    assert any(s["text"] == "示例选题3。签约手续已经办妥。" for s in segments)
    assert segments[-1]["text"] == "以上就是今天的全球新闻总结。感谢收听。我们明天见。"
    intro_parts = podcast_audio._speech_parts(segments[1])
    assert intro_parts[0].endswith("二零二六年十二月二十三日，星期三。")
    assert intro_parts[1] == INTRO_TRANSITION
    outro_parts = podcast_audio._speech_parts(segments[-1])
    assert outro_parts == [OUTRO]


def test_brand_uses_maple_and_silence_is_trimmed_to_target(tmp_path, monkeypatch, real_mp3):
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
    assert {call[:3] for call in used} == {("a", "af_maple", 1.3), ("z", "zf_001", 1.3)}
    assert [text for lang, _, _, text in used if lang == "a"] == [BRAND_SPOKEN]
    assert {call[3] for call in used} == {s["spoken"] for s in segments}
    final = tmp_path / "episode.mp3"
    actual = audio.assemble(folder, final, segments, paths)
    assert actual["speech_gaps"]["article-1"]["speech_gap_seconds"] == .95
    assert actual["speech_gaps"]["article-2"]["speech_gap_seconds"] == 1.15
    extra = actual["segments"]["article-1"] - actual["speech_seconds"]["article-1"]
    assert .79 < extra < .88
    assert podcast_audio._duration(paths["article-1"][0]) > 2.4  # unmodified cached audio
    assert actual["speech_seconds"]["article-1"] < 2.2

    asset = tmp_path / "assets" / "brand.mp3"
    asset.parent.mkdir()
    shutil.copyfile(real_mp3["short"], asset)
    custom = PodcastAudio(tmp_path, {**DEFAULT_SETTINGS, "assets": {"brand": asset.name}}, {})
    used.clear()
    assert custom.segments(folder, segments[:1], lambda *_: None)["brand"][0].name.startswith("brand-")
    assert not used


def test_intro_keeps_date_pause_and_chinese_outro_is_one_clip(tmp_path, monkeypatch, real_mp3):
    voiced = tmp_path / "phrase.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(real_mp3["short"]), "-af",
                    "adelay=160,apad=pad_dur=0.24", str(voiced)], check=True)

    languages = {}

    def synthesize(config, text, path):
        languages[text] = config["lang_code"]
        shutil.copyfile(voiced, path)

    monkeypatch.setattr(podcast_audio, "synthesize", synthesize)
    sample = [
        {"key": "intro", "spoken": "今天是星期三。" + INTRO_TRANSITION},
        {"key": "outro", "spoken": OUTRO},
    ]
    voice = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"model": "kokoro", "lang_code": "z", "speed": 1.2})
    folder = tmp_path / "segments"
    paths = voice.segments(folder, sample, lambda *_: None)
    assert [len(paths[key]) for key in ("intro", "outro")] == [2, 1]
    assert languages == {"今天是星期三。": "z", INTRO_TRANSITION: "z", OUTRO: "z"}
    output = voice.assemble(folder, tmp_path / "episode.mp3", sample, paths)
    assert output["phrase_gaps"] == {"intro": [0.55]}


def test_short_audio_uses_measured_speed_to_add_enough_ranked_backfill():
    snapshot = digest()
    grouped = queues(snapshot, DEFAULT_SETTINGS)
    count = {key: 5 for key in grouped}
    all_events = [event for group in grouped.values() for event in group["events"]]
    estimated = {event["event_id"]: 50 for event in all_events}
    speech = {event["event_id"]: 25 for key, group in grouped.items() for event in group["events"][:count[key]]}
    assert PodcastJobs._adjust(grouped, count, DEFAULT_SETTINGS, estimated, {"duration": 420, "segments": speech})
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
    with pytest.raises(podcast_audio.SegmentError) as failure:
        first.segments(folder, jobs, recorder)
    assert failure.value.keys == {"news"}
    assert "intro" in progress and "news" not in progress
    restarted = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"voice": "a"})
    paths = restarted.segments(folder, jobs, recorder)
    assert calls == {"成功测试。": 1, "失败测试。": 3}
    final = tmp_path / "mix.mp3"
    mixed = restarted.assemble(folder, final, jobs, paths, background=bed.name)
    assert 10.0 < mixed["duration"] < 10.3
    assert mixed["chapters"][0]["title"] == "科技"
    assert mixed["chapters"][0]["start_seconds"] > 4.5
    bed_inputs = ("-i", final)
    assert podcast_audio._mean_db(bed_inputs, seconds=1.8) > -45
    assert mixed["mix"]["speech_dbfs"] < -10
    assert mixed["mix"]["music_gap_dbfs"] == pytest.approx(mixed["mix"]["speech_dbfs"] - 8, abs=.2)
    assert mixed["mix"]["music_section_gap_dbfs"] == pytest.approx(mixed["mix"]["speech_dbfs"] - 4, abs=.2)
    assert mixed["mix"]["music_gap_dbfs"] - mixed["mix"]["music_under_speech_dbfs"] > 9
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
    prompts = []

    class EpisodeText:
        def chat(self, messages, **_kwargs):
            payload = json.loads(messages[-1]["content"])
            calls.append(payload)
            prompts.append(messages[0]["content"])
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
    assert technology.endswith("；其余见当日日报。") and "开源库增向量检索" not in technology
    assert business.startswith("【市场与商业】\n大韩航空完成合并；")
    assert business.endswith("；其余见当日日报。")
    assert "亚洲多家航空公司调整国际航线" in business
    assert "无关短语" not in preview["description"]
    for paragraph in (politics, technology, business):
        assert all(0 < len(item) <= 28 for item in paragraph.split("\n")[1].rstrip("。").split("；"))
    assert len(calls) == 1
    assert "逐字播报 headline" in prompts[0] and "只写紧接标题的新增信息" in prompts[0]
    assert "占位符已带的单位不要重复写" in prompts[0]
    sections = calls[0]["daily_digest_sections"]
    assert list(sections) == ["News", "Tech", "Biz"]
    for key, section in sections.items():
        events = sorted((event for event in snapshot["events"] if event["primary_category"] == key),
                        key=lambda event: (-event["score"], event["position"]))
        assert section["label"] == snapshot["categories"][key]
        assert list(section["headlines"].items()) == [(event["event_id"], event["headline"]) for event in events]
    assert "article-55" not in {item["event_id"] for item in calls[0]["script_items"]}
    assert preview["transcript"].endswith(OUTRO)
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
    folder = tmp_path / "episodes" / DAY
    assert not (folder / "revision-1.mp3").exists()
    assert (folder / "revision-2.mp3").is_file()
    assert queue.release(DAY, 1) is None
    assert client.head(release_path).location == f"/podcast/audio/{DAY}/2.mp3"
    assert client.head(release_path, follow_redirects=True).status_code == 200
    today = "/admin/podcast/today"
    assert client.post(today, headers=reader, json={"digest_date": DAY}).status_code == 403
    assert client.post(today, headers=admin, json={"digest_date": "2026-12-21"}).status_code == 409
    assert client.get(today, headers=admin).json["today"]["published_revision"] == 2
    for revision in (3, 4):
        queued = client.post(today, headers=admin, json={"digest_date": DAY})
        assert queued.status_code == 202 and queued.json["today"]["revision"] == revision
        assert queue.get(DAY)["published"]["revision"] == 2
    old_path = folder / "revision-2.mp3"
    unrelated = folder.parent / "2026-01-01" / "revision-2.mp3"
    unrelated.parent.mkdir()
    unrelated.write_bytes(b"other day")
    original_unlink = type(old_path).unlink

    def fail_old_file(file, *args, **kwargs):
        if file == old_path:
            raise PermissionError("busy")
        return original_unlink(file, *args, **kwargs)

    with monkeypatch.context() as busy:
        busy.setattr(type(old_path), "unlink", fail_old_file)
        queue.tick(public_origin="https://podcast.example.test")
    assert len(calls) == 3
    assert queue.get(DAY)["published"]["revision"] == 4
    assert queue.release(DAY, 2) is None
    assert old_path.is_file()
    restarted = PodcastJobs(tmp_path, queue.settings_timezone, queue.read_digest, queue.ai_service,
                            queue.tts_config, clock=lambda: queue.clock() + R2_RELEASE_RETRY_SECONDS)
    restarted.tick(public_origin="https://podcast.example.test")
    assert not old_path.exists()
    assert (folder / "revision-4.mp3").is_file()
    assert unrelated.read_bytes() == b"other day"
    assert client.get(release_path).location == f"/podcast/audio/{DAY}/4.mp3"
    assert client.get(f"/podcast/audio/{DAY}/5.mp3").status_code == 404
    items = ET.fromstring(client.get("/podcast/feed.xml").data).findall("./channel/item")
    assert len(items) == 1 and items[0].findtext("guid") == first.json["guid"]
    assert items[0].find("enclosure").get("url").endswith("/4.mp3")
    queue.ai_unavailable = lambda: True
    assert client.post(today, headers=admin, json={"digest_date": DAY}).status_code == 409
    assert queue.get(DAY)["revision"] == 4



@pytest.mark.parametrize("clip", ["episode", "short", "long"])
def test_restart_between_assembly_commit_and_automatic_release(tmp_path, real_mp3, clip):
    origin = "https://example.test"
    timezone = lambda: "Asia/Shanghai"
    config = {"enabled": True, "auto_publish": True, "cover_url": origin + "/cover.png"}
    queue = PodcastJobs(tmp_path, timezone, lambda _: None, lambda _: FakeText(), lambda: {}, clock=lambda: NOW)
    settings = queue.settings(config)
    episode = queue.enqueue(DAY, scheduled=True)
    folder = tmp_path / "episodes" / DAY
    folder.mkdir(parents=True)
    file = folder / "revision-1.mp3"
    shutil.copyfile(real_mp3[clip], file)
    episode["draft"] = {
        "title": "261223-每日全球新闻总结", "transcript": "新闻试听", "selected": [{"event_id": "article-1"}],
        "media": file.name, "audio": {**inspect_audio(file), "segments": {"article-1": 1}}, "snapshot": digest(), "settings": settings,
    }
    queue._save(episode, "ready")
    restarted = PodcastJobs(tmp_path, timezone, lambda _: None, lambda _: FakeText(), lambda: {}, clock=lambda: NOW)
    restarted.tick(public_origin=origin)
    assert restarted.get(DAY)["state"] == "published"
    assert restarted.release(DAY, 1)["digest_snapshot"]["generation_id"] == "digest-version-1"


def test_missing_news_audio_is_not_ready():
    draft = {"transcript": "只有开场白。", "selected": [], "audio": {"segments": {"intro": 10}}}
    with pytest.raises(PodcastError, match="缺少新闻正文"):
        PodcastJobs._check_stories(draft)
    draft["selected"] = [{"event_id": "article-1"}]
    with pytest.raises(PodcastError, match="缺少已选新闻"):
        PodcastJobs._check_stories(draft)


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
    deletes = []

    class FakeBucket:
        def delete_object(self, Bucket, Key):
            assert Bucket == "example-podcast" and Key == uploaded[0]
            deletes.append(Key)
            if len(deletes) == 1:
                raise podcast_storage.PodcastStorageError("temporary outage")
            objects.pop(Key, None)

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
        local_file = tmp_path / "episodes" / DAY / f"revision-{queue.get(DAY)['revision']}.mp3"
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

    # Replacing today's released episode must survive an upload failure and a restart.
    original_guid = queue.get(DAY)["guid"]
    reachable[0] = False
    assert client.post("/admin/podcast/today", headers=admin, json={"digest_date": DAY}).status_code == 202
    queue.tick(public_origin=site)
    assert queue.get(DAY)["state"] == "ready" and queue.get(DAY)["published"]["revision"] == 1
    assert ET.fromstring(objects[feed_key]).find("./channel/item/enclosure").get("url") == audio_url
    rss_reachable[0] = False
    reachable[0] = True
    current[0] += R2_RELEASE_RETRY_SECONDS
    queue = PodcastJobs(tmp_path, queue.settings_timezone, queue.read_digest, queue.ai_service,
                        queue.tts_config, audio_class=Audio, clock=lambda: current[0])
    queue.tick(public_origin=site)
    assert queue.get(DAY)["published"]["revision"] == 2
    assert not deletes and objects[uploaded[0]] == samples
    assert queue.release(DAY, 1)["audio_url"] == audio_url
    assert client.get(config_url, headers=admin).json["feed_sync"]["state"] == "retry"
    rss_reachable[0] = True
    current[0] += R2_RELEASE_RETRY_SECONDS
    queue = PodcastJobs(tmp_path, queue.settings_timezone, queue.read_digest, queue.ai_service,
                        queue.tts_config, audio_class=Audio, clock=lambda: current[0])
    queue.tick(public_origin=site)
    assert queue.release(DAY, 1) is None
    assert queue.release(DAY, 2)["revision"] == 2
    latest = ET.fromstring(objects[feed_key]).findall("./channel/item")
    assert len(latest) == 1 and latest[0].findtext("guid") == original_guid
    new_url = latest[0].find("enclosure").get("url")
    assert new_url != audio_url and new_url == queue.get(DAY)["published"]["audio_url"]
    assert client.get(f"/podcast/audio/{DAY}/1.mp3").location == new_url
    assert deletes == [uploaded[0]] and objects[uploaded[0]] == samples
    assert queue.get(DAY)["state"] == "published"
    queue.tick(public_origin=site)
    assert len(deletes) == 1
    current[0] += R2_RELEASE_RETRY_SECONDS
    queue = PodcastJobs(tmp_path, queue.settings_timezone, queue.read_digest, queue.ai_service,
                        queue.tts_config, audio_class=Audio, clock=lambda: current[0])
    queue.tick(public_origin=site)
    assert deletes == [uploaded[0]] * 2
    assert uploaded[0] not in objects and objects[uploaded[-1]] == samples
    assert feed_key in objects
    audio_url = new_url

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


@pytest.mark.parametrize("failures, expected", [
    (set(), "published"),
    ({"article-1", "article-4", "article-7"}, "published"),
    ({"article-1", "article-2", "article-3", "article-4"}, "failed"),
    ({"intro"}, "failed"),
])
def test_daily_release_retries_and_omits_only_limited_story_failures(tmp_path, real_mp3, failures, expected):
    now = [NOW]
    origin = "https://example.test"

    class Audio:
        voice_key = "test"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 14

        def segments(self, _folder, segments, _progress):
            missing = failures.intersection(item["key"] for item in segments)
            if missing:
                raise podcast_audio.SegmentError("tts failed", missing)
            return {}

        def assemble(self, _folder, target, segments, _paths, **_kwargs):
            shutil.copyfile(real_mp3["short"], target)
            return {**inspect_audio(target), "segments": {item["key"]: 0.1 for item in segments}}

    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(10),
                        lambda _: FakeText(), lambda: {}, clock=lambda: now[0], audio_class=Audio)
    queue.settings({"enabled": True, "auto_publish": True, "cover_url": origin + "/cover.png"})
    queue.enqueue(DAY, scheduled=True)
    for _ in range(2 if failures else 0):
        queue.tick(public_origin=origin)
        assert queue.get(DAY)["state"] == "retry"
        now[0] += 61
    queue.tick(public_origin=origin)
    episode = queue.get(DAY)
    assert episode["state"] == expected
    if expected == "published":
        draft = episode["draft"]
        assert set(draft.get("tts_omitted", [])) == failures
        assert draft["coverage"]["unfilled"] == len(failures)
        assert draft["coverage"]["tts_omitted"] == len(failures)
        assert sum(draft["section_counts"].values()) == len(draft["selected"]) == 10 - len(failures)
        assert failures.isdisjoint(row["event_id"] for row in episode["published"]["selected"])
        assert failures.isdisjoint(row["key"] for row in draft["segments"])
    else:
        assert episode["published"] is None


def test_speed_specific_calibration_and_fixed_pause_estimate(tmp_path, monkeypatch):
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: None, lambda _: FakeText(), lambda: {})
    normal, fast = [PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"model": "kokoro", "speed": speed})
                    for speed in (1.0, 1.3)]
    segments = [{"key": f"article-{i}", "spoken": "这是一条完整的新闻。"} for i in range(10)]
    queue._remember_rate(normal, DAY, segments, {"speech_seconds": {row["key"]: 3 for row in segments}})
    monkeypatch.setattr(fast, "calibrate", lambda *_: 10)
    rate = queue._calibrated_rate(fast)
    assert rate > queue._calibrated_rate(normal)
    estimate = podcast_audio.estimate_episode_seconds
    assert estimate(segments, rate, "") < estimate(segments, queue._calibrated_rate(normal), "")
    assert estimate(segments, rate, "theme.mp3") - estimate(segments, rate, "") in (5, 6)
    assert estimate(segments, 100000, "") == 9  # Nine fixed gaps, independent of voice speed.


def test_resuming_at_new_speed_resets_stale_selection(tmp_path):
    class Audio:
        def __init__(self, _root, _settings, config):
            self.voice_key = str(config["speed"])

        def calibrate(self, *_):
            return 10

        def segments(self, *_):
            raise AudioError("stop after planning")

    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(), lambda _: FakeText(),
                        lambda: {"speed": 1.3}, audio_class=Audio, clock=lambda: NOW)
    episode = queue.enqueue(DAY)
    episode["draft"].update(voice_profile="1.0", rate=3, section_counts={"News": 1, "Tech": 0, "Biz": 0},
                            shortened=["article-3"], tts_omitted=["article-1"])
    queue._save(episode, "retry")
    queue.tick()
    draft = queue.get(DAY)["draft"]
    assert draft["tts_speed"] == 1.3 and draft["rate"] > 3
    assert sum(draft["section_counts"].values()) > 1
    assert not draft["shortened"] and "tts_omitted" not in draft


def test_feed_pronunciation_regressions_and_repeated_units():
    from digest_facts import render_fact_text

    fact = {"key": "f1", "display": "2026年", "kind": "date", "value": "2026", "unit": "", "status": "reported"}
    assert render_fact_text("{f1}年出口管制法案", [fact], require_slots=True) == "2026年出口管制法案"
    assert prepare_spoken("2025年年4月，12人人失踪。") == "二零二五年四月，十二人失踪。"
    assert prepare_spoken("二零二六年年十一月") == "二零二六年十一月"
    assert prepare_spoken("2026年年初，年年增长，人人受益。") == "二零二六年年初，年年增长，人人受益。"
    assert prepare_spoken("歼-10CE，气温-10°C") == "歼十C E，气温负十摄氏度"


def test_feed_english_summary_uses_chinese_title_and_avoids_empty_sections():
    from podcast_script import has_chinese

    assert has_chinese("中国人ABCDEFG") and not has_chinese("中国ABCDEFGH")
    data = digest(3)
    data["events"][0].update(headline="演员去世", summary="Obituary: Clint Eastwood")
    data["events"][1].update(headline="English only", summary="No translation")
    data["events"][2].update(headline="停火前夜基辅遭袭", summary="Overnight strike in Kyiv")
    ordered = queues(data, DEFAULT_SETTINGS)
    segments, selected = compose(ordered, dict.fromkeys(ordered, 1),
                                 {"article-1": "English script only."}, datetime(2026, 12, 24), {})
    assert len(selected) == 2
    assert [s["text"] for s in segments if s["key"].startswith("article-")] == ["停火前夜基辅遭袭。", "演员去世。"]
    assert len([s for s in segments if s.get("chapter")]) == 2


@pytest.mark.parametrize("reply", [None, "invalid response", '{"items": []}'])
def test_script_failure_uses_daily_retry_policy_across_restart(tmp_path, monkeypatch, reply):
    import daily_summary_config as policy
    monkeypatch.setattr(policy, "DAILY_SUMMARY_RETRY_INTERVAL_SECONDS", 81)
    monkeypatch.setattr(policy, "DAILY_SUMMARY_MAX_RETRIES", 2)
    now = [NOW]
    calls = []

    class Service:
        def chat(self, *_args, **_kwargs):
            calls.append(now[0])
            if reply is None:
                raise RuntimeError("private provider details")
            return reply

    class Audio:
        voice_key = "calibrated"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 10

        def segments(self, *_):
            pytest.fail("No episode synthesis without a valid AI script")

    def restart():
        return PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(3), lambda _: Service(),
                           lambda: {}, audio_class=Audio, clock=lambda: now[0])

    queue = restart()
    queue.enqueue(DAY, scheduled=True)
    for attempt in range(1, 4):
        queue.tick()
        episode = queue.get(DAY)
        assert episode["state"] == ("failed" if attempt == 3 else "retry")
        assert "private provider details" not in episode["error"]
        assert not episode["draft"].get("script") and not episode["published"]
        now[0] += 80
        queue = restart()
        queue.tick()
        assert len(calls) == attempt
        now[0] += 1
    queue.tick()
    assert len(calls) == 3
    queue.retry(DAY)
    queue.tick()
    assert queue.get(DAY)["draft"]["script_failures"] == 1
    assert queue.get(DAY)["state"] == "retry"


def test_recovered_script_is_reused_during_audio_retries(tmp_path, monkeypatch):
    import daily_summary_config as policy
    monkeypatch.setattr(policy, "DAILY_SUMMARY_RETRY_INTERVAL_SECONDS", 75)
    monkeypatch.setattr(policy, "DAILY_SUMMARY_MAX_RETRIES", 3)
    now, calls, audio_calls = [NOW], [], []

    class Service(FakeText):
        def chat(self, messages, **kwargs):
            calls.append(now[0])
            if len(calls) < 4:
                raise TimeoutError()
            return super().chat(messages, **kwargs)

    class Audio:
        voice_key = "test"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 10

        def segments(self, *_):
            audio_calls.append(now[0])
            raise AudioError("audio failure")

    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(3), lambda _: Service(),
                        lambda: {}, audio_class=Audio, clock=lambda: now[0])
    queue.enqueue(DAY)
    for delay in (75, 75, 75, 60, 60):
        queue.tick()
        assert queue.get(DAY)["state"] == "retry"
        now[0] += delay
    queue.tick()
    assert queue.get(DAY)["state"] == "failed"
    assert len(calls) == 4 and len(audio_calls) == 3


@pytest.mark.parametrize("interrupt", ["scheduled", "script", "segments", "assemble", "ready"])
def test_ai_outage_blocks_workflow_and_regenerates_once_after_restart(tmp_path, real_mp3, interrupt):
    now = [NOW]
    outage = [interrupt == "scheduled"]
    events = []
    site = "https://example.test"

    def stage(name):
        events.append(name)
        if interrupt == name and events.count(name) == 1:
            outage[0] = True

    class Service(FakeText):
        def chat(self, messages, **kwargs):
            stage("script")
            return super().chat(messages, **kwargs)

    class Audio:
        voice_key = "test"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 10

        def segments(self, *_):
            stage("segments")
            return {}

        def assemble(self, _folder, target, segments, _paths, **_kwargs):
            stage("assemble")
            shutil.copyfile(real_mp3["short"], target)
            return {**inspect_audio(target), "segments": {item["key"]: 0.1 for item in segments}}

    def restart():
        return PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(3),
                           lambda _: Service(), lambda: {}, clock=lambda: now[0],
                           audio_class=Audio, ai_unavailable=lambda: outage[0])

    queue = restart()
    queue.settings({"enabled": True, "auto_publish": True, "cover_url": site + "/cover.png",
                    "generate_at": "07:00", "wait_minutes": 30})
    original = queue.enqueue(DAY, scheduled=True)
    if interrupt == "ready":
        original["draft"]["script"] = {"article-1": "旧台本"}
        queue._save(original, "ready")
        outage[0] = True
        with pytest.raises(PodcastError, match="已暂停"):
            queue.publish(DAY, site)
    queue.tick(public_origin=site)
    assert queue.get(DAY)["state"] == "ai_paused"
    assert not queue.list(released=True)
    if interrupt in {"scheduled", "ready"}:
        assert not events
    else:
        assert events[-1] == interrupt
    before = len(events)
    now[0] += 4 * 3600
    queue = restart()
    queue.tick(public_origin=site)
    assert len(events) == before
    outage[0] = False
    queue.tick(public_origin=site)
    assert events[before:] == ["script", "segments", "assemble"]
    episode = queue.get(DAY)
    assert episode["state"] == "published" and episode["guid"] == original["guid"]
    assert episode["published"]["revision"] == 1
    outage[0] = True
    queue.tick(public_origin=site)
    outage[0] = False
    queue.tick(public_origin=site)
    assert len(queue.list(released=True)) == 1 and len(events) == before + 3


def test_resume_waits_for_enabled_schedule_and_rebuilds_missing_digest(tmp_path):
    outage, recovered = [True], []
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: None, lambda _: FakeText(),
                        lambda: {}, clock=lambda: NOW, ai_unavailable=lambda: outage[0],
                        recover_digest=lambda day: recovered.append(day) or digest(3))

    class Audio:
        voice_key = "test"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 10

        def segments(self, *_):
            raise AudioError("stop after writing")

    queue.audio_class = Audio
    queue.settings({"enabled": True})
    queue.enqueue(DAY, scheduled=True)
    queue.tick()
    assert queue.get(DAY)["state"] == "ai_paused"
    queue.settings({"enabled": False})
    outage[0] = False
    queue.tick()
    assert queue.get(DAY)["state"] == "ai_paused" and not recovered
    queue.settings({"enabled": True})
    queue.tick()
    assert recovered == [DAY] and queue.get(DAY)["draft"]["script"]
    assert queue.get(DAY)["state"] == "retry"


def test_lenient_copy_requires_source_evidence_and_preserves_fact_slots():
    from podcast_script import story_copy, validate_script

    event = digest(1)["events"][0]
    event.update(summary="公交调整方案拟增加12家合作企业。", headline="某市发布公交线路调整方案")
    order = {"Tech": {"events": [event]}}
    payload = [{"event_id": "article-1", "section": "Tech"}]
    text = "某市的公交调整方案涉及12家合作企业。"
    items = [{**payload[0], "text": text}]
    script = validate_script(items, payload, order)
    assert story_copy(event, script, set()) == (text, "lenient")
    assert not validate_script([{**payload[0], "text": text.replace("12", "13")}], payload, order)
    assert not validate_script([{**payload[0], "text": "项目预计投资12亿美元。"}], payload, order)
    assert not validate_script([{**payload[0], "text": text + "{f99}"}], payload, order)
    assert story_copy(event, {}, set())[1] == "source"


def test_native_number_experiment_keeps_special_readings():
    text = "2026年，第120届有1200家企业。195km，16.3GW，预算3000亿美元，增幅20%。"
    spoken = prepare_spoken(text, number_mode="native")
    for fragment in ("二零二六年", "第120届", "1200家", "195公里", "16.3吉瓦", "三千亿美元", "百分之二十"):
        assert fragment in spoken
    assert prepare_spoken("版本v1.2.3-v1.2.6") == "版本一点二点三到一点二点六"


def test_today_supersedes_running_draft_and_preserves_release_on_failure(tmp_path, real_mp3):
    runs = []
    class Audio:
        voice_key = "current"

        def __init__(self, *_):
            pass

        def calibrate(self, *_):
            return 14

        def segments(self, *args):
            runs.append(len(runs) + 1)
            if len(runs) == 2:
                queue.generate_today(DAY)
            if len(runs) == 3:
                raise AudioError("合成失败")
            return {}

        def assemble(self, _folder, target, segments, *_args, **_kwargs):
            shutil.copyfile(real_mp3["short"], target)
            return {**inspect_audio(target), "segments": {s["key"]: 1 for s in segments}}

    snapshot = digest(3)
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: snapshot,
                        lambda _: FakeText(), lambda: {}, clock=lambda: NOW, audio_class=Audio)
    queue.settings({"auto_publish": True, "cover_url": "https://example.test/cover.png"})
    episode = queue.generate_today(DAY)
    queue.tick(public_origin="https://example.test")
    assert queue.get(DAY)["published"]["revision"] == 1
    queue.generate_today(DAY)
    queue.tick(public_origin="https://example.test")
    assert queue.get(DAY)["state"] == "queued" and queue.get(DAY)["revision"] == 3
    assert queue.release(DAY, 2) is None
    queue.tick(public_origin="https://example.test")
    assert queue.get(DAY)["state"] == "retry"
    assert queue.list(released=True)[0]["published"]["revision"] == 1
    snapshot = None
    with pytest.raises(PodcastError, match="尚未定稿"):
        queue.generate_today(DAY)
    assert queue.get(DAY)["revision"] == 3
    snapshot = digest(4)
    queue.generate_today(DAY)
    queue.tick(public_origin="https://example.test")
    result = queue.list(released=True)
    assert len(result) == 1 and result[0]["guid"] == episode["guid"]
    assert result[0]["published"]["revision"] == 4
    assert len(result[0]["published"]["selected"]) == 4


def test_disabled_ai_waits_without_health_probe_and_retry_clears_omissions(tmp_path):
    queue = PodcastJobs(tmp_path, lambda: "Asia/Shanghai", lambda _: digest(3),
                        lambda _: FakeText(), lambda: {}, clock=lambda: NOW,
                        ai_configured=lambda: False, check_recovery=lambda: pytest.fail("unexpected probe"))
    queue.enqueue(DAY)
    queue.tick()
    assert queue.get(DAY)["state"] == "ai_paused"
    with pytest.raises(PodcastError, match="未配置"):
        queue.generate_today(DAY)
    queue.ai_configured = lambda: True
    queue._resume_paused(queue.settings())
    row = queue.get(DAY)
    row["draft"].update(tts_omitted=["article-1"], section_counts={"Biz": 0}, media="revision-1.mp3",
                        script={"article-1": "可信稿件。"})
    queue._save(row, "failed")
    assert queue.retry(DAY)["draft"] == {"script": {"article-1": "可信稿件。"}}


def test_mixed_language_pronunciation_and_phrase_boundaries():
    assert prepare_spoken("OpenAI和SpaceX，CEO谈API。") == "OpenAI和SpaceX，首席执行官谈API。"
    assert prepare_spoken("API价格为每百万token 1.75美元。") == "接口调用价格为每一百万个词元一点七五美元。"
    assert prepare_spoken("每百万token交易额。") == "每百万token交易额。"
    assert prepare_spoken("CEO谈API价格。", {"CEO": "总裁", "API": "接口"}) == "总裁谈接口价格。"
    for punctuation, target in [("，", .22), ("；", .30), ("。", .51), ("", .12)]:
        row = {"key": "article-1", "spoken": "甲" * 52 + punctuation + "乙" * 18 + "。"}
        assert podcast_audio._phrase_gaps(row) == [target]
        assert "".join(podcast_audio._speech_parts(row)) == row["spoken"]


def test_unsupported_english_brand_voice_uses_saved_profile(tmp_path, monkeypatch, real_mp3):
    calls = []

    def synth(config, text, target):
        calls.append((config["lang_code"], config["voice"]))
        if config["voice"] == "af_maple":
            raise AudioError("voice unavailable")
        shutil.copyfile(real_mp3["short"], target)

    monkeypatch.setattr(podcast_audio, "synthesize", synth)
    audio = PodcastAudio(tmp_path, DEFAULT_SETTINGS, {"model": "kokoro", "lang_code": "z", "voice": "zf_001"})
    audio.segments(tmp_path / "segments", [{"key": "brand", "spoken": BRAND_SPOKEN}], lambda *_: None)
    assert calls == [("a", "af_maple"), ("a", "zf_001")]


def test_asr_admin_credentials_do_not_enter_episode_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "SECRET_KEY", "local-test-secret-podcast-1234567890")
    monkeypatch.setattr(models, "get_user", lambda uid: {"role": "admin" if uid == 1 else "user", "token_version": 0})
    monkeypatch.setattr(models, "record_access", lambda _: None)
    monkeypatch.setattr("podcast_jobs.assert_ai_endpoint_url", lambda url: url)
    queue = PodcastJobs(tmp_path, lambda: "UTC", lambda day: None, lambda _: None, lambda: {})
    app = Flask(__name__)
    register_podcast_routes(app, lambda: queue)
    client = app.test_client()
    admin = {"Authorization": "Bearer " + auth.create_token(1, "admin")}
    reader = {"Authorization": "Bearer " + auth.create_token(2, "user")}
    path = "/admin/podcast/asr-config"
    assert client.get(path, headers=reader).status_code == 403
    assert client.put(path, headers=reader, json={"clear": True}).status_code == 403
    assert client.put(path, headers=admin, json=[]).status_code == 400
    endpoint = "https://asr.example.test/v1"
    public = {"endpoint": endpoint, "has_api_key": True, "model": "gateway/asr"}
    assert client.put(path, headers=admin, json={"endpoint": endpoint, "api_key": "test"}).status_code == 400
    assert client.post(path + "/models", headers=reader, json={}).status_code == 403
    assert client.post(path + "/models", headers=admin, json={"endpoint": endpoint}).status_code == 400

    def list_models(url, **kwargs):
        assert url == endpoint + "/models"
        assert kwargs["headers"]["Authorization"] == "Bearer example-secret"
        assert kwargs["max_redirects"] == 0
        result = Response()
        result.status_code = 200
        result._content = b'{"data":[{"id":"gateway/asr"},{"id":"gateway/asr"},{},{"id":"sensevoice"}]}'
        result._content_consumed = True
        return result

    monkeypatch.setattr("model_catalog.safe_get", list_models)
    listing = client.post(path + "/models", headers=admin, json={"endpoint": endpoint, "api_key": "example-secret"})
    assert listing.json == {"models": ["gateway/asr", "sensevoice"]}
    assert queue._asr_config() is None
    assert client.put(path, headers=admin, json={"endpoint": endpoint + "/audio/transcriptions",
                                                "api_key": "Bearer example-secret", "model": "gateway/asr"}).json == public
    assert client.get(path, headers=admin).json == public
    assert client.put(path, headers=admin, json={"endpoint": endpoint, "api_key": "", "model": "gateway/asr"}).json == public
    assert client.post(path + "/models", headers=admin, json={"endpoint": endpoint}).json == listing.json
    assert client.post(path + "/models", headers=admin, json={"endpoint": endpoint + "/other"}).status_code == 400
    for data in ({"endpoint": endpoint + "/other"}, {"endpoint": endpoint + "?token=x", "api_key": "a"},
                 {"endpoint": endpoint, "api_key": "key\nheader"}):
        assert client.put(path, headers=admin, json={**data, "model": "gateway/asr"}).status_code == 400
    assert queue._asr_config()["authorization"] == "Bearer example-secret"
    assert "example-secret" not in json.dumps(queue.settings())
    probe = path + "/test"
    assert client.post(probe, headers=reader).status_code == 403
    monkeypatch.setattr("podcast_routes.get_podcast_config", lambda: {})
    assert client.post(probe, headers=admin).status_code == 409
    voice = dict(enabled=True, endpoint="https://tts.example.test", model="kokoro", voice="zf_001",
                 authorization="Bearer tts")
    monkeypatch.setattr("podcast_routes.get_podcast_config", lambda: voice)
    from test_podcast_followup import gap_file
    monkeypatch.setattr(PodcastAudio, "_speech", lambda self, root, text, attempts: gap_file(root / "test.wav"))

    def recognize(config, path, seconds, timeout):
        assert config == queue._asr_config() and config["model"] == "gateway/asr"
        return [{"word": c, "start": i / 20, "end": (i+1) / 20} for i, c in enumerate("大家好欢迎收听今天的新闻")]

    monkeypatch.setattr("podcast_tuning._recognize", recognize)
    assert client.post(probe, headers=admin).json == {"ok": True, "timestamps": 12}
    assert not queue.settings()["speech_tuning"]
    queue.settings({"speech_tuning": True}, partial=True)
    assert client.put(path, headers=admin, json={"clear": True}).status_code == 200
    assert not queue.settings()["speech_tuning"]
    assert client.post(probe, headers=admin).status_code == 409
    assert queue._asr_config() is None


def test_retired_r2_audio_requires_matching_bucket_guid_and_revision(monkeypatch):
    cfg = dict(endpoint="https://example.test", bucket="podcast", public_origin="https://audio.example.test",
               access_key_id="key", secret_access_key="secret")
    guid = "urn:uuid:00000000-0000-0000-0000-000000000001"
    url = cfg["public_origin"] + "/podcast/" + "0"*31 + "1/1-" + "a"*64 + ".mp3"
    destination = podcast_storage.r2_destination(cfg)
    monkeypatch.setattr(podcast_storage, "_r2_client", lambda *a, **kw: pytest.fail("wrong object"))
    for target, original in [(url, destination + "-other"), (url.replace("audio.", "other."), ""),
                             (url.replace("/1-", "/2-"), destination), (url.replace("01/", "02/"), destination),
                             (cfg["public_origin"] + "/podcast/feed.xml", destination)]:
        with pytest.raises(podcast_storage.PodcastStorageError):
            podcast_storage.delete_replaced_episode(cfg, guid, 1, target, original)
