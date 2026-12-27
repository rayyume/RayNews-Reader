"""Opt-in transcription and conservative edits before podcast mixing."""
import json
from contextlib import contextmanager

import pytest

import podcast_tuning
from podcast_audio import PodcastAudio, RATE, _duration
from podcast_jobs import PodcastError, PodcastJobs
from podcast_tuning import analyze
from test_podcast_followup import gap_file


CONFIG = {"model": "kokoro", "lang_code": "z", "speed": 1.23, "endpoint": "https://example.test/v1",
          "auth_type": "authorization", "authorization": "Bearer example"}


def tokens(text):
    return [{"word": c, "start": i*.18, "end": i*.18+.06} for i, c in enumerate(text)]


def test_toggle_persists_without_changing_schedule(tmp_path, monkeypatch):
    jobs = PodcastJobs(tmp_path, lambda: "UTC", lambda _: {}, lambda _: None, lambda: CONFIG)
    assert jobs.settings()["speech_tuning"] is False
    jobs.settings({"enabled": True, "generate_at": "09:00"})
    with pytest.raises(PodcastError, match="ASR"):
        jobs.settings({"speech_tuning": True}, partial=True)
    monkeypatch.setattr("podcast_jobs.assert_ai_endpoint_url", lambda url: url)
    jobs.asr_settings({"endpoint": CONFIG["endpoint"], "api_key": "test-key", "model": "sensevoice"})
    jobs.settings({"speech_tuning": True}, partial=True)
    assert jobs.settings()["speech_tuning"] and jobs.settings()["generate_at"] == "09:00"
    with pytest.raises(PodcastError):
        jobs.settings({"speech_tuning": "false"}, partial=True)
    jobs.settings({"speech_tuning": False}, partial=True)
    assert jobs.settings()["enabled"]


def test_real_gap_and_time_anchors_are_both_required(tmp_path, monkeypatch):
    raw = gap_file(tmp_path / "input.wav")
    original = raw.read_bytes()
    audio = PodcastAudio(tmp_path, {}, CONFIG)
    assert audio.review is None
    calls = []

    @contextmanager
    def post(url, **kwargs):
        assert url == CONFIG["endpoint"] + "/audio/transcriptions"
        assert kwargs["max_redirects"] == 0
        assert kwargs["headers"]["Authorization"] == CONFIG["authorization"]
        assert kwargs["data"]["timestamp_granularities[]"] == "word"
        assert kwargs["data"]["model"] == "custom-asr"
        assert kwargs["files"]["file"][1].read() == original
        calls.append(url)

        class Response:
            def raise_for_status(self):
                pass

            def iter_content(self, size):
                yield json.dumps({"words": [{"word": "智", "start": .2, "end": .26},
                                            {"word": "能", "start": .89, "end": .95}]}).encode()

        yield Response()

    monkeypatch.setattr(podcast_tuning, "safe_post", post)
    audio = PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG)
    audio.enable_review({**CONFIG, "model": "custom-asr"})
    stats = dict(clips=10, shortened=0)
    for _ in range(2):
        result = audio._review_timing(tmp_path, tmp_path, "智能。", raw, stats)
        assert _duration(result) < .75
    assert raw.read_bytes() == original and len(calls) == 1
    assert audio._review_timing(tmp_path, tmp_path, "智，能。", raw, stats) == raw


def test_unavailable_stops_requests_without_changing_audio(tmp_path, monkeypatch):
    def fail(*args):
        raise TimeoutError()

    monkeypatch.setattr(podcast_tuning, "_recognize", fail)
    audio = PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG)
    audio.enable_review({**CONFIG, "model": "custom-asr"})
    for i in range(4):
        raw = gap_file(tmp_path / f"input-{i}.wav")
        assert audio._review_timing(tmp_path, tmp_path, "人工智能", raw, {}) == raw
    assert audio.review.stats["unavailable"] == 2


def test_itn_hints_and_no_fabricated_digit_boundaries():
    words = tokens("过去24小时")
    assert analyze("过去二十四小时", words, [], [], RATE, 1.23) == ([], None, 1)
    words = tokens("银企直联")
    gap = [(int(.42*RATE), int(.54*RATE))]
    assert not analyze("银企直联", words, [], gap, RATE, 1.23)[0]
    assert analyze("银企直联", words, ["银企直联"], gap, RATE, 1.23)[0] == gap
    assert not analyze("银企直联", words, ["银企直联"], [], RATE, 1.23)[0]
    assert analyze("内容完全不同", words, [], gap, RATE, 1.23) is None


@pytest.mark.parametrize("improved", [True, False])
def test_one_alternative_requires_better_transcription(tmp_path, monkeypatch, improved):
    audio = PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG)
    audio.enable_review({**CONFIG, "model": "custom-asr"})
    raw = gap_file(tmp_path / "input.wav")
    alternate = gap_file(tmp_path / "new.wav")
    text = "连续四年每年训练"
    bad = tokens("连续四年年每年训练")

    def speech(directory, variant, attempts):
        assert attempts == 1 and variant.replace(" ", "") == text
        return alternate

    monkeypatch.setattr(audio, "_speech", speech)
    monkeypatch.setattr(audio.review, "recognize", lambda p, _: tokens(text) if improved and p == alternate else bad)
    stats = dict(clips=5, shortened=0)
    result = audio._review_timing(tmp_path, tmp_path, text, raw, stats)
    assert result == (alternate if improved else raw)
    assert audio.review.stats["retried"] == 1
    assert audio._review_timing(tmp_path, tmp_path, text, raw, stats) == result
    assert audio.review.stats["retried"] == 1


@pytest.mark.parametrize("timestamps", [[], [{"word": "字", "start": 2, "end": 1}],
                                         [{"word": "字", "start": 0, "end": 240}]])
def test_bad_timestamps_and_expired_budget_preserve_original(tmp_path, monkeypatch, timestamps):
    raw = gap_file(tmp_path / "input.wav")
    audio = PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG)
    audio.enable_review({**CONFIG, "model": "custom-asr"})

    @contextmanager
    def post(*args, **kwargs):
        class Response:
            def raise_for_status(self):
                pass

            def iter_content(self, size):
                yield json.dumps({"words": timestamps}).encode()
        yield Response()

    monkeypatch.setattr(podcast_tuning, "safe_post", post)
    assert audio._review_timing(tmp_path, tmp_path, "测试内容", raw, {}) == raw
    assert audio.review.stats["unavailable"] == 1
    audio.review.remaining = 0
    assert audio._review_timing(tmp_path, tmp_path, "测试内容", raw, {}) == raw
    assert audio.review.stats["unavailable"] == 1


def test_itn_serial_percentages_and_approximate_readings():
    for original, heard in [
        ("三六零披露", "360披露"), ("同比增长百分之三点六", "同比增长3.6%"),
        ("两万五千件", "25000件"), ("二零三零未来计划", "2030未来计划"),
        ("二零二六年", "2026年"),
    ]:
        assert analyze(original, tokens(heard), [], [], RATE, 1.23) == ([], None, 1)
    assert analyze("同比增长百分之三点六", tokens("同比增长3.7%"), [], [], RATE, 1.23)[2] < 1


def test_local_homophone_and_rephrasing_protect_unseen_names():
    text = "要求叫停原高尔夫球场建设"
    words = tokens(text.replace("原", "远"))
    gap = [(int(.79*RATE), int(.89*RATE))]
    assert not analyze(text, words, ["原高尔夫球场"], gap, RATE, 1.23)[0]
    gap = [(int(.79*RATE), int(.9*RATE))]
    assert analyze(text, words, ["原高尔夫球场"], gap, RATE, 1.23)[0] == gap
    alternatives = list(podcast_tuning.variants(text+"，继续协商。", 5, ["叫停原高尔夫球场"]))
    assert len(set(alternatives)) == 2
    assert all("叫停原高尔夫球场" in v for v in alternatives)


def test_voiced_outlier_requires_duration_and_phrase_context(tmp_path):
    import math
    import wave
    from array import array

    path = tmp_path / "voiced.wav"
    def tone(freq, gain):
        return array("h", (int(gain*math.sin(2*math.pi*freq*i/RATE)) for i in range(RATE))).tobytes()

    with wave.open(str(path), "wb") as w:
        w.setparams((1,2,RATE,0,"NONE","not compressed"))
        w.writeframes(tone(150, 2000) + tone(260, 10000))
    normal = [(i,i*.15,(i+1)*.15,False) for i in range(4)]
    for start, end, guarded, expected in [
        (.7,1.15,True,[(5,"pitch_stress")]), (.1,.55,True,[(5,"drawn_out")]),
        (.7,1.15,False,[]), (.89,1.06,True,[]),
    ]:
        assert podcast_tuning._prosody(path, normal+[(5,start,end,guarded)], 1.23) == expected


def test_dynamic_hints_protect_forced_cuts_and_overlap():
    from podcast_preparation import broadcast_phrases
    phrase = "星云智算研究院"
    parts = broadcast_phrases("甲"*56+phrase+"发布公告。", 60, ["星云智算", "智算研究院"])
    assert any(phrase in p.text for p in parts)
    area = "占地五十八点八公顷的园区"
    parts = broadcast_phrases("这里正在建设"+area+"已经开放。",60,[area])
    assert len(parts) == 1


def test_linked_pause_can_move_soft_break_past_whole_object(tmp_path, monkeypatch):
    audio = PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG)
    audio.enable_review({**CONFIG, "model": "custom-asr"})
    text = "正在加快蓝图编制工作"
    raw = gap_file(tmp_path / "input.wav")
    alternative = gap_file(tmp_path / "new.wav")
    submitted = []

    def synth(directory, variant, attempts):
        submitted.append(variant)
        return alternative

    def assess(text, words, hints, gaps, rate, speed, *, path, issues):
        if path == raw:
            issues.append((5, "linked_pause"))
            return [(RATE//3, RATE//2)], None, 1
        return [], None, 1

    monkeypatch.setattr(audio, "_speech", synth)
    monkeypatch.setattr(audio.review, "recognize", lambda *_: tokens(text))
    monkeypatch.setattr("podcast_audio.analyze", assess)
    result = audio._review_timing(tmp_path, tmp_path, text, raw, dict(clips=10), ["蓝图编制"])
    assert result == alternative
    assert submitted == ["正在加快蓝图编制 工作"]
    assert audio.review.stats["replaced"] == 1


def test_asr_probe_safe_errors(tmp_path, monkeypatch):
    from requests import HTTPError, Response
    path = gap_file(tmp_path / "test.wav")
    denied = Response()
    denied.status_code = 403
    for error, message in [(KeyError("words"), "时间戳"), (HTTPError("private", response=denied), "鉴权失败")]:
        def fail(*args):
            raise error
        monkeypatch.setattr(podcast_tuning, "_recognize", fail)
        with pytest.raises(ValueError, match=message):
            podcast_tuning.probe_recognition(CONFIG, path, "你好")


def test_old_tuning_flag_without_asr_does_not_inherit_tts(tmp_path):
    jobs = PodcastJobs(tmp_path, lambda: "UTC", lambda _: {}, lambda _: None, lambda: CONFIG)
    with jobs.database() as db:
        db.execute("INSERT INTO settings VALUES (1, ?)", (json.dumps({"speech_tuning": True}),))
    assert jobs.asr_settings() == {"endpoint": "", "model": "", "has_api_key": False}
    assert not jobs.settings()["speech_tuning"]
    assert PodcastAudio(tmp_path, {"speech_tuning": True}, CONFIG).review is None


def test_probe_rejects_sentence_timestamps_and_wrong_time_scale(tmp_path, monkeypatch):
    path = gap_file(tmp_path / "test.wav")
    text = "大家好欢迎收听今天的新闻"
    coarse = [{"word": text[:6], "start": 0, "end": .5}, {"word": text[6:], "start": .6, "end": 1}]
    monkeypatch.setattr(podcast_tuning, "_recognize", lambda *args: coarse)
    with pytest.raises(ValueError, match="粒度过粗"):
        podcast_tuning.probe_recognition(CONFIG, path, text)
    tiny = [{"word": c, "start": i/100, "end": (i+1)/100} for i, c in enumerate(text)]
    monkeypatch.setattr(podcast_tuning, "_recognize", lambda *args: tiny)
    with pytest.raises(ValueError, match="覆盖过短"):
        podcast_tuning.probe_recognition(CONFIG, path, text)


def test_legacy_asr_upgrade_preserves_model_and_credentials(tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path / "podcast.db") as db:
        db.execute("CREATE TABLE asr_settings(singleton INTEGER PRIMARY KEY, endpoint TEXT, api_key TEXT)")
        db.execute("INSERT INTO asr_settings VALUES (1, 'https://example.test/v1', 'saved')")
    jobs = PodcastJobs(tmp_path, lambda: "UTC", lambda _: {}, lambda _: None, lambda: CONFIG)
    assert jobs.asr_settings() == {"endpoint": CONFIG["endpoint"], "has_api_key": True, "model": "sensevoice"}
    assert jobs._asr_config()["authorization"] == "Bearer saved"
