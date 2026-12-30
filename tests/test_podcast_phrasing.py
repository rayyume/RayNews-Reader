"""General Mandarin phrase review, independent of any one day's news."""
from datetime import date
import json
import re
import wave

import pytest

import podcast_audio
import podcast_phrasing
from podcast_audio import PodcastAudio, RATE, _duration, _quiet_intervals
from podcast_preparation import (kokoro_zh_input, prepare_spoken, protected_spans,
                                 speech_phrases, story_phrasing)
from podcast_script import compose, queues, request_script
from podcast_tuning import analyze, confirms_repair, number_cues, variants
from test_podcast_tuning import CONFIG, tokens


def _pause(text, position, duration=.24, style="adjacent"):
    """One measured pause following the character at position-1."""
    words = tokens(re.sub("[，。 ]", "", text))
    start = words[position-1]["start"] + .14
    end = start + duration
    for w in words[position:]:
        w["start"] += duration - .04
        w["end"] += duration - .04
    if style == "adjacent":
        for a, b in zip(words, words[1:]):
            a["end"] = b["start"]
    return words, [(round(start*RATE), round(end*RATE))]


@pytest.mark.parametrize("term", ["水力发电站", "研究", "计算机", "新加坡", "生产成本", "半导体", "高速公路", "互联网"])
@pytest.mark.parametrize("style", ["adjacent", "short"])
def test_unmarked_dictionary_words_survive_splitting_and_are_reviewed_at_every_offset(term, style):
    for offset in range(1, len(term)):
        text = "甲" * (60-offset) + term + "已经公布。"
        parts = speech_phrases(text, 60)
        assert "".join(p.text for p in parts) == text and term in parts[1].text
        words, gap = _pause(term, offset, style=style)
        issues = []
        assert analyze(term, words, (), gap, RATE, 1.23, issues=issues) == (gap, None, 1)
        assert issues == [(offset, "linked_pause")]
        assert analyze(term, words, (), [], RATE, 1.23) == ([], None, 1)


@pytest.mark.parametrize("text,position", [
    ("中国科学院发布消息", 5), ("气象部门，发布提醒", 4), ("量子 计算", 2),
    ("研究。中心", 2), ("二零二八年十二月", 5), ("十二月三十一日", 3),
    ("二十八日星期一", 4), ("六点到十二点", 2), ("六点到十二点", 3),
])
def test_long_breath_at_an_ordinary_or_explicit_break_is_preserved(text, position):
    words, gap = _pause(text, position, .35)
    assert analyze(text, words, [], gap, RATE, 1.23) == ([], None, 1)


def test_short_breath_between_whole_constituents_is_allowed_inside_long_names():
    text = "全国人民代表大会常务委员会"
    for duration, expected in ((.12, False), (.26, True)):
        words, gap = _pause(text, 4, duration)
        assert bool(analyze(text, words, [], gap, RATE, 1.23)[0]) is expected
    words, gap = _pause("互联网", 2, .12)
    assert analyze("互联网", words, [], gap, RATE, 1.23)[0] == gap


def test_onset_only_needs_the_right_two_characters_and_the_correct_audio_window():
    text = "公司公布生产成本"
    words, gap = _pause(text, 6)
    assert analyze(text, words, [], gap, RATE, 1.23)[0] == gap
    assert not analyze(text, words, [], [(0, RATE//4)], RATE, 1.23)[0]
    coarse = [*words[:4], dict(words[5], word="生产", start=words[4]["start"]), *words[6:]]
    assert not analyze(text, coarse, [], gap, RATE, 1.23)[0]
    assert not analyze(text, [dict(words[0], word=text)], [], gap, RATE, 1.23)[0]
    assert analyze("毫不相关的另一条新闻", words, [], gap, RATE, 1.23) is None


def test_explicit_dictionary_quotation_and_recurring_terms_need_no_asr_or_editor():
    text = "星云智算研究院正式成立。今天星云智算研究院启动“青杉一期”，使用XR。"
    lexicon = {"XR": "扩展现实", "XYZ": "不存在的别名"}
    spoken = prepare_spoken(text, lexicon)
    hints = story_phrasing(text, spoken, [], lexicon, "expand")
    assert set(hints) == {"星云智算研究院", "青杉一期", "扩展现实"}
    assert "量子计算" in podcast_phrasing.recurring_terms("量子计算取得进展", "量子计算是研究方向。")
    assert "自动驾驶" in podcast_phrasing.recurring_terms("自动驾驶有进展", "自动驾驶的安全引发关注。")
    assert not podcast_phrasing.recurring_terms("中国科学院发布报告", "中国科学院发布了公告。")
    assert not podcast_phrasing.recurring_terms("星云智算", "星云，智算。")
    assert "星云智算研究院" in [spoken[i:j] for i, j in protected_spans(spoken, hints)]


def test_unavailable_dictionary_keeps_dates_and_editor_terms(monkeypatch):
    monkeypatch.setattr(podcast_phrasing, "_tokenizer", lambda: None)
    text = "银企直联将在十二月二十八日接受测试"
    hints = ["银企直联"]
    spans = protected_spans(text, hints)
    assert [text[i:j] for i, j in spans] == ["银企直联", "十二月二十八日"]
    assert not podcast_phrasing.compound_breaks(text, spans)
    assert not podcast_phrasing.recurring_terms(text, text)
    words, gap = _pause(text, 2)
    assert analyze(text, words, hints, gap, RATE, 1.23)[0] == gap
    assert kokoro_zh_input("三十一名选手") == "三十壹名选手"
    assert kokoro_zh_input("三十一支球队") == "三十一支球队"


def test_concurrent_cold_start_and_missing_pos_dictionary(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import io
    tokenizer = podcast_phrasing._tokenizer()
    calls = []

    def broken_labels():
        calls.append(True)
        return io.BytesIO(b"incomplete")

    monkeypatch.setattr(tokenizer, "get_dict_file", broken_labels)
    # Use a fresh cache without leaking its fallback into the other tests.
    monkeypatch.setattr(podcast_phrasing, "_word_roles",
                        podcast_phrasing._load_once(podcast_phrasing._word_roles.__wrapped__))
    ready = Barrier(4)

    def request(_):
        ready.wait(timeout=5)
        return kokoro_zh_input("三十一支球队")

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(request, range(4))) == ["三十一支球队"] * 4
    assert len(calls) == 1
    assert protected_spans("互联网服务") == [(0, 5)]


def test_join_uses_approved_fact_and_does_not_introduce_new_copy():
    event = {"event_id": "article-1", "headline": "青屿试验区迎来新企业", "primary_category": "Tech",
             "score": 90, "position": 1, "summary": "多家企业签署合作协议。",
             "facts": [{"key": "f1", "display": "31家", "kind": "number", "value": "31",
                        "unit": "家", "status": "reported"}]}
    ordered = queues({"events": [event]})
    hints = {}

    class Editor:
        def chat(self, messages, **kwargs):
            assert "join" in messages[0]["content"]
            return json.dumps({"items": [dict(event_id="article-1", section="Tech",
                                              text="共有{f1}企业签约。", join=["{f1}企业", "{f2}企业", "虚构专名"])]})

    _, script, _ = request_script(Editor(), ordered, {"Tech": 1}, {"article-1": 30}, 5, {}, phrasing=hints)
    story = compose(ordered, {"Tech": 1}, script, date(2026, 12, 28), {}, phrasing=hints)[0][-2]
    assert story["phrasing"] == ["三十一家企业"]
    assert "31家企业" in story["text"] and "虚构" not in story["spoken"]
    actual = kokoro_zh_input(story["spoken"])
    assert "三十壹家企业" in [actual[i:j] for i,j in protected_spans(actual, story["phrasing"])]
    assert all("三十壹家企业" in v for v in variants(actual, actual.index("壹"), story["phrasing"]))


@pytest.mark.parametrize("written,spoken", [
    ("31名代表", "三十一名代表"), ("101名乘客", "一百零一名乘客"),
    ("21家企业", "二十一家企业"), ("11元", "十一元"), ("31趟列车", "三十一趟列车"),
    ("3.21美元", "三点二一美元"), ("1.1元", "一点一元"),
    ("6.1GW", "六点一吉瓦"), ("2.1公顷", "二点一公顷"), ("3.1个百分点", "三点一个百分点"),
    ("4.1兆瓦", "四点一兆瓦"), ("5.1级", "五点一级"), ("3.1km/h", "三点一公里每小时"),
])
def test_compound_terminal_one_has_its_own_tone_only_on_kokoro_requests(tmp_path, written, spoken):
    assert prepare_spoken(written) == spoken
    actual = PodcastAudio(tmp_path, {}, CONFIG)._provider_text(spoken)
    assert "壹" in actual and actual.replace("壹", "一") == spoken
    assert kokoro_zh_input(actual) == actual
    assert analyze(actual, tokens(spoken), [], [], RATE, 1.23) == ([], None, 1)
    assert PodcastAudio(tmp_path, {}, CONFIG)._provider_text(spoken, "a") == spoken
    assert PodcastAudio(tmp_path, {}, dict(CONFIG, model="other"))._provider_text(spoken) == spoken


def test_other_ones_and_orders_of_magnitude_are_unchanged():
    text = "一名乘客，一家企业，一百万元，五十一万家，三十一亿元，百分之三点一，三点二一亿美元，十一月，星期一。"
    assert kokoro_zh_input(text) == text
    assert analyze("三十壹名", tokens("三十亿名"), [], [], RATE, 1.23)[2] < 1
    assert number_cues("三点二壹美元", tokens("三点二亿美元"))
    assert not number_cues("三点二壹美元", tokens("3.21美元"))
    assert not number_cues("研究进展", tokens("眼就进展"))


@pytest.mark.parametrize("source,term", [
    ("0.929亿份", "九千二百九十万份"), ("1.134亿股", "一点一三四亿股"),
    ("1.618亿美元", "一点六一八亿美元"), ("3.439港元", "三点四三九港元"),
    ("6.1GW", "六点壹吉瓦"), ("4.1kWh", "四点壹千瓦时"),
])
def test_decimal_units_stay_intact_and_do_not_change_scale(source, term):
    assert kokoro_zh_input(prepare_spoken(source)) == term
    assert protected_spans(term) == [(0, len(term))]
    for offset in range(1, len(term)):
        words, gap = _pause(term.replace("壹", "一"), offset)
        assert analyze(term, words, [], gap, RATE, 1.23)[0] == gap


def test_subunit_amounts_use_only_exact_conversions_for_standalone_values():
    assert prepare_spoken("0.31亿次，0.616亿美元，0.7081亿港元，0.0002亿件。") == (
        "三千一百万次，六千一百六十万美元，七千零八十一万港元，两万件。")
    assert prepare_spoken("0.12亿股至0.31亿股，0.12亿股到0.31亿股。") == (
        "零点一二亿股至零点三一亿股，零点一二亿股到零点三一亿股。")
    assert prepare_spoken("0.12亿股 至 0.31亿股") == "零点一二亿股至零点三一亿股"
    assert prepare_spoken("0.91亿元，-0.315亿元，0.00001亿元，0.30亿元，0.5亿元。") == (
        "九千一百万元，负零点三一五亿元，零点零零零零一亿元，零点三零亿元，零点五亿元。")
    assert prepare_spoken("0.929亿份", number_mode="native") == "0.929亿份"


@pytest.mark.parametrize("text,expected", [
    ("本届比赛共有三十一支球队参加", "三十壹支"),
    ("这座城市共开通了二十一条公交线路", "二十壹条"),
    ("公司在上午收到了十一笔订单", "十壹笔"),
    ("调查涉及一百零一例疑似病例", "一百零壹例"),
    ("今年共有四十一部影片入围", "四十壹部"),
    ("当晚有三十一架飞机降落", "三十一架"),
    ("这家企业生产了三十一台设备", "三十一台"),
])
def test_classifier_in_context_and_intact_count(text, expected):
    request = kokoro_zh_input(text)
    assert request.replace("壹", "一") == text
    assert expected in [request[i:j] for i, j in protected_spans(request)]
    assert kokoro_zh_input(request) == request
    assert all(expected in t for t in variants(request, request.index(expected)+1, ()))


def test_two_soft_breaks_use_only_word_edges_and_never_change_a_count():
    text = "新能源电池的生产成本持续下降"
    assert list(variants(text, text.index("成"), [])) == [
        "新能源电池的生产成本 持续下降", "新能源电池的 生产成本 持续下降"]
    for alternative in variants("今年新增三十壹名工作人员", 6, []):
        assert "三十壹名" in alternative and "工作人员" in alternative


def _clip(path, seconds=2.1, quiet=None):
    pcm = bytearray(b"\xe8\x03" * round(RATE*seconds))
    if quiet:
        left, right = quiet
        pcm[2*left:2*right] = bytes(2*(right-left))
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return path


def test_second_candidate_must_have_measured_coverage_and_decisions_are_reused(tmp_path, monkeypatch):
    audio = PodcastAudio(tmp_path, {}, CONFIG)
    audio.enable_review({})
    text = "当地生产成本继续下降"
    words, gap = _pause(text, 4)
    source = _clip(tmp_path / "source.wav", quiet=gap[0])
    first = _clip(tmp_path / "coarse.wav")
    second = _clip(tmp_path / "good.wav")
    submitted = []

    def speech(directory, variant, attempts):
        assert attempts == 1
        submitted.append(variant)
        return first if len(submitted) == 1 else second

    results = {source: words, first: [dict(word=text, start=0., end=2.)], second: tokens(text)}
    monkeypatch.setattr(audio, "_speech", speech)
    monkeypatch.setattr(audio.review, "recognize", lambda path, _: results[path])
    for _ in range(2):
        result = audio._review_timing(tmp_path, tmp_path, text, source, dict(clips=10, shortened=0))
        assert result == second
    assert submitted == ["当地生产成本 继续下降", "当地 生产成本 继续下降"]
    assert audio.review.stats["flagged"] == audio.review.stats["replaced"] == 1
    assert audio.review.stats["retried"] == 2
    assert not confirms_repair(text, [(4, "linked_pause")], words, 1.23)


@pytest.mark.parametrize("reason", ["budget", "failed", "unaligned", "same_gap", "duration", "wrong_count"])
def test_rejected_retries_only_shorten_verified_silence_once(tmp_path, monkeypatch, reason):
    audio = PodcastAudio(tmp_path, {}, CONFIG)
    audio.enable_review({})
    text = "当地生产成本下降三成"
    words, gap = _pause(text, 4)
    original = _clip(tmp_path / "input.wav", quiet=gap[0])
    saved = original.read_bytes()
    other = _clip(tmp_path / "alt.wav", seconds=3. if reason == "duration" else 2.1,
                  quiet=gap[0] if reason == "same_gap" else None)
    if reason == "budget":
        audio.review.remaining = 4.

    def speak(*args, **kwargs):
        if reason == "failed":
            raise podcast_audio.AudioError("unavailable")
        return other

    def recognize(p, _):
        if p == original or reason == "same_gap":
            return words
        if reason == "unaligned":
            return tokens("完全不同的转写")
        return tokens(text.replace("三成", "四成") if reason == "wrong_count" else text)

    monkeypatch.setattr(audio, "_speech", speak)
    monkeypatch.setattr(audio.review, "recognize", recognize)
    for _ in range(2):
        stats = dict(clips=10, shortened=0)
        edited = audio._review_timing(tmp_path, tmp_path, text, original, stats)
        assert stats["shortened"] == 1 and _duration(edited) < _duration(original)
        assert not _quiet_intervals(edited, 1.23)
    assert original.read_bytes() == saved
    assert audio.review.stats["shortened"] == 1 and audio.review.stats["replaced"] == 0
    assert audio.review.stats["retried"] == (0 if reason == "budget" else 2)
    assert audio.review.stats["budget_skipped"] == (1 if reason == "budget" else 0)


def test_numeric_disagreement_time_in_mixed_audio_and_private_admin_status(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import shutil
    from flask import Flask
    import auth
    import models
    from podcast_routes import register_podcast_routes
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("需要 FFmpeg")
    clips = {}
    segments = []
    heard = {}
    for i, text in enumerate(["大家一起收听新闻", "每股盈利三点二一美元"]):
        key = f"article-{i}"
        segments.append({"key": key, "spoken": text + "。"})
        path = tmp_path / f"raw-{i}.wav"
        podcast_audio._ffmpeg("-f", "lavfi", "-i", "sine=frequency=240:sample_rate=24000",
                               "-t", "2.5", "-ac", "1", path)
        clips[key] = [path]
        heard[path] = tokens(text.replace("一美元", "亿美元"))
    audio = PodcastAudio(tmp_path, {"assets": {}}, CONFIG)
    audio.enable_review({})
    monkeypatch.setattr(audio.review, "recognize", lambda path, _: heard[path])
    metadata = audio.assemble(tmp_path, tmp_path/"output.mp3", segments, clips)
    timing = metadata["timing"]
    start = metadata["segments"]["article-0"]
    assert timing["number_checks"] == 1
    assert timing["number_review"] == [{"key": "article-1", "start_seconds": start}]
    assert timing["recognition"]["replaced"] == 0 and "亿美元" not in json.dumps(metadata, ensure_ascii=False)
    day = "2026-12-28"
    episode = dict(digest_date=day, state="ready", revision=3, error="", published=None,
                   draft={"media": "file", "audio": metadata, "transcript": "private text"})
    monkeypatch.setattr(auth, "SECRET_KEY", "local-test-secret-podcast-1234567890")
    monkeypatch.setattr(models, "get_user", lambda uid: {"role": "admin" if uid == 1 else "user", "token_version": 0})
    monkeypatch.setattr(models, "record_access", lambda _: None)
    app = Flask(__name__)
    register_podcast_routes(app, lambda: SimpleNamespace(latest_digest_day=lambda: day, get=lambda _: episode))
    client = app.test_client()
    url = "/admin/podcast/today"
    assert client.get(url, headers={"Authorization": "Bearer " + auth.create_token(2, "user")}).status_code == 403
    headers = {"Authorization": "Bearer " + auth.create_token(1, "admin")}
    status = client.get(url, headers=headers).json["today"]
    assert status["speech_review"] == dict(number_checks=[start], replaced=0, shortened=0, incomplete=False)
    assert "private" not in str(status)
    episode["state"] = "queued"
    assert "speech_review" not in client.get(url, headers=headers).json["today"]
    episode["state"] = "ready"
    timing["version"] = 3
    assert "speech_review" not in client.get(url, headers=headers).json["today"]


def test_review_preview_validates_configuration_and_reuses_first_synthesis(tmp_path, monkeypatch, capsys):
    import sys
    from scripts import preview_podcast_speech as cli
    monkeypatch.setattr("tts_service.assert_ai_endpoint_url", lambda value: value)
    monkeypatch.setattr("podcast_jobs.assert_ai_endpoint_url", lambda value: value)
    tts, asr = tmp_path/"tts.json", tmp_path/"asr.json"
    tts.write_text(json.dumps({**CONFIG, "authorization": "Bearer test-private-tts"}))
    asr.write_text(json.dumps(dict(endpoint="https://transcribe.test/v1/audio/transcriptions", model="asr",
                                   api_key="Bearer test-private-asr")))
    output, baseline = tmp_path/"review.mp3", tmp_path/"baseline.mp3"
    args = ["preview", "--tts-config", str(tts), "--output", str(output)]
    recognition = ["--asr-config", str(asr)]
    comparison = ["--baseline-output", str(baseline)]
    calls = []
    original = {"article-1": ["first"]}

    def render(self, *args):
        calls.append("synthesized")
        return original

    def mix(self, directory, destination, segments, paths):
        assert paths is original
        if self.review is None:
            calls.append("baseline")
        else:
            assert self.review.config == dict(endpoint="https://transcribe.test/v1", model="asr",
                                               auth_type="authorization", authorization="Bearer test-private-asr")
            calls.append("review")
        destination.write_bytes(calls[-1].encode())
        return {"duration": 30, "loudness": {}, "timing": {"shortened": 1}}

    monkeypatch.setattr(PodcastAudio, "segments", render)
    monkeypatch.setattr(PodcastAudio, "assemble", mix)
    monkeypatch.setattr(cli, "inspect_audio", lambda *a, **kw: {})
    for invalid in (["preview", *recognition], args+comparison,
                    args+recognition+["--baseline-output", str(output)]):
        monkeypatch.setattr(sys, "argv", invalid)
        with pytest.raises(SystemExit):
            cli.main()
    assert not calls
    monkeypatch.setattr(sys, "argv", args+recognition+comparison)
    cli.main()
    assert calls == ["synthesized", "baseline", "review"]
    assert output.read_bytes() == b"review" and baseline.read_bytes() == b"baseline"
    with pytest.raises(SystemExit):
        cli.main()
    logs = capsys.readouterr()
    assert "test-private" not in logs.out+logs.err and "transcribe.test" not in logs.out+logs.err


def test_preview_local_script_replaces_examples_offline(tmp_path, monkeypatch, capsys):
    import sys
    from scripts import preview_podcast_speech as cli
    monkeypatch.setattr(podcast_audio, "synthesize", lambda *_: pytest.fail("unexpected TTS request"))
    script = tmp_path/"stories.txt"
    monkeypatch.setattr(sys, "argv", ["preview", "--input", str(script)])
    for data in (None, b"\n \n", b"\xff"):
        if data is not None:
            script.write_bytes(data)
        with pytest.raises(SystemExit):
            cli.main()
    script.write_text("  这里有21名选手。\n\n青山天文台发布观测报告。\n", encoding="utf-8-sig")
    cli.main()
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 4
    assert lines[2:] == ["article-1 这里有二十壹名选手。", "article-2 青山天文台发布观测报告。"]


@pytest.mark.parametrize("replacement,safe", [("心言就", True), ("新眼就", True), ("新材料", False)])
def test_homophone_anchors_require_pronunciation_and_two_matching_neighbors(replacement, safe):
    text = "一项关于睡眠质量的新研究今天发表"
    words, gap = _pause(text.replace("新研究", replacement), text.index("究"))
    issues = []
    aligned, _, score = analyze(text, words, (), gap, RATE, 1.23, issues=issues)
    assert bool(aligned) == safe
    assert bool(issues) == safe
    assert score < 1
    words, gap = _pause("新眼就今天正式发表", 2)
    assert not analyze("新研究今天正式发表", words, (), gap, RATE, 1.23)[0]


@pytest.mark.parametrize("count", ["数小时", "几分钟", "数十个", "数百万人", "几个月", "数千公里", "数亿美元"])
def test_indefinite_measurements_preserve_the_original_wording(count):
    text = "甲" * 59 + count + "。"
    assert prepare_spoken(text) == text
    assert count in speech_phrases(text, 60)[1].text
    words, gap = _pause(count, 1)
    assert analyze(count, words, [], gap, RATE, 1.23)[0] == gap
    for phrase in ("人数", "指数", "参数", "次数"):
        sample = phrase + "年内增长"
        assert all(sample[a:b] != "数年" for a, b in protected_spans(sample))


def test_two_close_homophones_do_not_mask_a_measured_word_internal_gap():
    text = "抵达哈瓦那前数小时已发出通知"
    for spelling, accepted in [("纳前述", True), ("纳后述", False), ("纳前六", False), ("北前述", False)]:
        at = text.index("小")
        words, gap = _pause(text.replace("那前数", spelling), at, .28)
        issues = []
        safe, _, _ = analyze(text, words, [], gap, RATE, 1.23, issues=issues)
        assert bool(safe) is accepted
        assert ((at, "linked_pause") in issues) is accepted


def test_same_sounding_quantity_is_a_cue_and_cannot_authorize_a_cut():
    text = "目前共有三十壹名代表参会"
    words, gap = _pause(text.replace("壹", "亿"), text.index("壹"))
    aligned, retry, score = analyze(text, words, (), gap, RATE, 1.23)
    assert not aligned and retry == text.index("壹") and score < 1
    assert number_cues(text, words)


def test_episode_reviews_all_originals_before_spending_retries(tmp_path, monkeypatch):
    engine = PodcastAudio(tmp_path, {}, CONFIG)
    engine.enable_review({})
    requests, recognized, log = [], {}, []
    cases = [("当地生产成本持续下降", "当地生产成本持续下降", 4),
             ("当地的新研究今天发表", "当地的新眼就今天发表", 5),
             ("当地共有三十壹名代表", "当地共有三十亿名代表", None)]
    for i, (text, heard, at) in enumerate(cases):
        words, gaps = _pause(heard, at) if at else (tokens(heard), [])
        clip = _clip(tmp_path/f"raw{i}.wav", quiet=gaps[0] if gaps else None)
        requests.append((clip, text, ()))
        recognized[clip] = words

    def recognize(path, seconds):
        log.append(path.name)
        return recognized[path]

    def speech(directory, variant, attempts):
        assert attempts == 1
        log.append(variant.replace(" ", ""))
        raise podcast_audio.AudioError("cannot improve")

    monkeypatch.setattr(engine.review, "recognize", recognize)
    monkeypatch.setattr(engine, "_speech", speech)
    for _ in range(2):
        engine._plan_review(tmp_path, [*requests, *requests], 15)
    assert log == ["raw0.wav", "raw1.wav", "raw2.wav", cases[2][0], cases[1][0], cases[0][0]]
    assert engine.review.stats["retried"] == 3 and engine.review.stats["replaced"] == 0
    assert engine.review.stats["flagged"] == 3


@pytest.mark.parametrize("prefix,term,suffix", [
    ("学生参观", "海川科学研究院", "学习新技术"),
    ("公司宣布收购", "南风科技有限公司", "并公布财报"),
    ("代表团考察", "宏景材料研究所", "之后前往机场"),
    ("本次测试由", "明川声学实验室", "负责"),
    ("研究团队希望提高", "产品可靠性", "并降低成本"),
    ("报告涉及", "供应链稳定性", "和物流效率"),
])
def test_automatic_compound_does_not_swallow_a_verb(prefix, term, suffix):
    text = prefix + term + suffix
    protected = [text[i:j] for i, j in protected_spans(text)]
    assert term in protected
    for k in [len(prefix), len(prefix+term)]:
        words, gap = _pause(text, k)
        assert not analyze(text, words, [], gap, RATE, 1.23)[0]


def test_nonhomophone_word_substitution_can_retry_but_cannot_authorize_a_wave_edit():
    text = "当地政府将在本周五公布有关地质研究的安排和后续计划"
    first = text.index("研究")
    words, gap = _pause(text.replace("研究", "检查"), first+1)
    edits, retry, score = analyze(text, words, (), gap, RATE, 1.23)
    assert score >= .90 and retry == first and not edits


def test_replacement_is_measured_against_initial_word_boundaries(tmp_path, monkeypatch):
    text = "位于南湾的远航智能装备研究中心正式成立"
    words, gap = _pause(text, text.index("智能"), duration=.21)
    audio = PodcastAudio(tmp_path, {}, CONFIG)
    audio.enable_review({})
    original = _clip(tmp_path/"before.wav", seconds=4.1, quiet=gap[0])
    retry = _clip(tmp_path/"unchanged.wav", seconds=4.1, quiet=gap[0])
    variants_sent = []
    def synthesize(directory, variant, attempts):
        variants_sent.append(variant)
        return retry
    monkeypatch.setattr(audio, "_speech", synthesize)
    monkeypatch.setattr(audio.review, "recognize", lambda *_: words)
    corrected = audio._review_timing(tmp_path, tmp_path, text, original, {"clips": 10, "shortened": 0})
    assert len(variants_sent) == 2 and variants_sent[1].startswith("位于南湾的 远航")
    assert audio.review.stats["replaced"] == 0
    assert _duration(corrected) < _duration(original) and not _quiet_intervals(corrected, 1.23)


def test_linked_pause_with_both_artificial_intelligence_shortcuts_removed(monkeypatch):
    import podcast_preparation as prep
    monkeypatch.setattr(prep, "_SPOKEN_GROUP",
                        re.compile(prep._SPOKEN_GROUP.pattern.replace("|人工智能|", "|")))
    text = "去年十个人工智能项目已经落地"
    assert not any("人工智能" in m[0] for m in prep._SPOKEN_GROUP.finditer(text))
    at = text.index("能")
    words, gap = _pause(text, at, .29)
    issues = []
    assert analyze(text, words, (), gap, RATE, 1.23, issues=issues)[0] == gap
    assert issues == [(at, "linked_pause")]
    assert next(variants(text, at, ())) == "去年十个人工智能 项目已经落地"


def test_kokoro_context_hint_only_precedes_a_substantive_continuation():
    for following in ("芯片", "企业", "数据中心", "法律草案", "技术"):
        text = "加快发展人工智能" + following + "。"
        actual = kokoro_zh_input(text)
        assert " 人工智能 " in actual and actual.replace(" ", "") == text
        assert kokoro_zh_input(actual) == actual
    for text in ("发展人工智能。", "人工智能医疗。", "利用人工智能提高效率。",
                 "讨论人工智能的应用。", "新的基础设施建设项目。", "中国航空航天领域取得新进展。"):
        assert kokoro_zh_input(text) == text


@pytest.mark.parametrize("text,term", [
    ("新能源公交车的运营成本比去年有所下降", "运营成本"),
    ("平台服务能力持续提升", "服务能力"),
    ("提高生产效率", "生产效率"),
])
def test_nominal_groups_respect_the_predicate(text, term):
    spans = [text[i:j] for i, j in protected_spans(text)]
    assert term in spans
    words, gap = _pause(text, text.index(term) + 2, .30)
    assert analyze(text, words, (), gap, RATE, 1.23)[0] == gap
    if not text.endswith(term):
        words, gap = _pause(text, text.index(term) + len(term), .3)
        assert analyze(text, words, (), gap, RATE, 1.23)[0] == []


def test_retries_do_not_isolate_an_aspect_particle_or_a_modal():
    for text, word, bad in [("代表团今天参观了海川环境研究中心", "参观", "参观 了"),
                            ("公司将达到年度目标", "达到", "将 达到")]:
        alternatives = list(variants(text, text.index(word)+1, ()))
        assert alternatives and all(bad not in alt for alt in alternatives)


@pytest.mark.parametrize("source,recognized", [
    ("降幅为负百分之二点八", "降幅为-2.8%"),
    ("同比正百分之十二", "同比＋１２％"),
    ("上升千分之五", "上升5‰"),
    ("按万分之三计算", "按3‱计算"),
    ("每户一千二百三十四点五六元", "每户1,234.56元"),
    ("两户家庭和两艘船", "2户家庭和2艘船"),
    ("今天拨打九一一报警", "今天拨打911报警"),
])
def test_itn_does_not_invent_numeric_cues(source, recognized):
    assert not number_cues(source, tokens(recognized))
    assert analyze(source, tokens(recognized), (), [], RATE, 1.23) == ([], None, 1)


def test_multiple_number_cues_use_real_onsets_and_retry_edge_values():
    text = "每股收益三点二壹美元图书借阅量增长了百分之十一"
    heard = text.replace("壹", "亿").replace("十一", "十亿")
    words = tokens(heard)
    assert number_cues(text, words) == (words[4]["start"], words[heard.index("百")]["start"])
    assert number_cues("收益为负百分之三", tokens("收益为百分之三"))
    assert number_cues("同比上涨百分之三", tokens("同比上涨"))
    for text in ("图书借阅量增长了百分之十一", "三十一名代表在会议上发言"):
        words = tokens(text.replace("一", "亿"))
        assert analyze(text, words, (), [], RATE, 1.23)[1] == text.index("一")


def test_cue_accounts_for_earlier_clip_padding_silence_and_edge_trim(tmp_path, monkeypatch):
    text = "当地生产成本继续下降预计每股盈利达到三点二壹美元"
    words, gap = _pause(text.replace("壹", "亿"), 4, .30)
    raw = _clip(tmp_path/"cue.wav", seconds=5., quiet=gap[0])
    with wave.open(str(raw), "rb") as source:
        params, samples = source.getparams(), source.readframes(source.getnframes())
    quiet = int(.20 * RATE)
    with wave.open(str(raw), "wb") as source:
        source.setparams(params)
        source.writeframes(bytes(quiet*2) + samples[quiet*2:])
    engine = PodcastAudio(tmp_path, {}, CONFIG)
    engine.enable_review({})
    monkeypatch.setattr(engine.review, "recognize", lambda *_: words)
    points = []
    selected = engine._review_timing(tmp_path, tmp_path, text, raw, {"clips": 1, "shortened": 0},
                                     cue_times=points)
    trimmed = podcast_audio._trim_edges(selected, tmp_path)
    assert _duration(trimmed) < _duration(selected) < _duration(raw)
    starts = podcast_audio._listening_points(3.3, [raw, selected], [raw, trimmed],
                                              [5., _duration(trimmed)], [.51], {1: points})
    actual = words[text.index("三")]["start"]
    corrected = actual - (_duration(raw) - _duration(trimmed))
    assert list(starts) == [round(3.3 + 5 + .51 + corrected - 1.5, 2)]


def test_sparse_event_ids_and_exact_fact_slots_guide_the_script_without_rewriting_sources():
    from copy import deepcopy
    from digest_facts import collect_facts, mark_fact_slots
    from podcast_script import digest_headlines_by_section

    summaries = ["初步计票显示，得票率为84.7%。", "草案共6章81条。"]
    events = []
    for n, text in zip((911, 52), summaries):
        facts = collect_facts([dict(id=n, title="简讯", summary=text)])
        events.append(dict(event_id=f"article-{n}", primary_category="News", headline="议会公布最新进展",
                           position=len(events), score=90, summary=text, facts=facts))
    # Legacy digests can still carry the retired flags.
    events[1]["facts"][0]["disputed"] = True
    events[1]["fact_conflicts"] = [{"kind": "number"}]
    events[1]["supplements"] = [{"headline": "草案条文", "summary": "共有81条。"}]
    snapshot = {"events": events}
    original = deepcopy(snapshot)
    ordered = queues(snapshot)
    hints = {}

    class Editor:
        def chat(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            template = payload["output_template"]
            items = template["items"]
            assert [r["event_id"] for r in items] == list(template["description"]) == ["article-911", "article-52"]
            assert all(r["section"] == "News" and r["join"] == [] for r in items)
            first, second = payload["script_items"]
            assert first["summary"] == "初步计票显示，得票率为{f1}。"
            assert second["summary"] == "草案共{f1}章{f2}条。"
            assert second["facts"]["f1"] == "6"
            assert second["supplements"][0]["summary"] == "共有{f2}条。"
            items[0]["text"], items[1]["text"] = first["summary"], second["summary"]
            return json.dumps(template)

    counts = {"News": 2}
    _, script, _ = request_script(Editor(), ordered, counts, {r["event_id"]: 30 for r in events},
                                  5, digest_headlines_by_section(snapshot), phrasing=hints)
    parts, selection = compose(ordered, counts, script, date(2026, 12, 29), {}, phrasing=hints)
    assert [s["copy_method"] for s in selection] == ["strict", "strict"]
    assert all(any(part["text"].endswith(body) for part in parts) for body in summaries)
    assert snapshot == original
    six = events[1]["facts"][0]
    assert mark_fact_slots("6章，16章，6.5%，2026年。", [six]) == "{f1}章，16章，6.5%，2026年。"
    assert mark_fact_slots("6章", [six, dict(six, key="f3")]) == "6章"
