"""Speech regressions from 261228. Use the same text path with and without ASR."""

from datetime import date, timedelta
import sys

import pytest

import podcast_audio
from podcast_preparation import kokoro_zh_input, prepare_spoken, protected_spans, speech_chunks
from podcast_script import compose, queues
from podcast_tuning import analyze, variants
from scripts import preview_podcast_speech


@pytest.mark.parametrize("review", [False, True])
def test_weekday_cannot_become_an_isolated_clause(tmp_path, monkeypatch, review):
    config = {"model": "kokoro", "lang_code": "z", "speed": 1.23}
    audio = podcast_audio.PodcastAudio(tmp_path, {}, config)
    if review:
        audio.enable_review({})
    sent = []

    def record(config, text, target):
        sent.append(text)
        raise podcast_audio.AudioError("captured")

    monkeypatch.setattr(podcast_audio, "synthesize", record)
    for day, suffix in enumerate("一二三四五六日"):
        when = date(2026, 12, 28) + timedelta(days=day)
        segments, _ = compose({}, {}, {}, when, {})
        intro = segments[1]
        assert f"{when.month}月{when.day}日，星期{suffix}。" in intro["text"]
        part, transition = podcast_audio._speech_parts(intro)
        assert transition.startswith("接下来")
        assert podcast_audio._phrase_gaps(intro) == [.55]
        with pytest.raises(podcast_audio.AudioError):
            audio._speech(tmp_path, part, attempts=1)
        assert sent[-1] == part.replace("日，星期", "日星期")
        assert sent[-1].endswith(f"日星期{suffix}。")
    for changed, lang in [({"model": "other"}, "z"), ({}, "a")]:
        engine = podcast_audio.PodcastAudio(tmp_path, {}, {**config, **changed})
        with pytest.raises(podcast_audio.AudioError):
            engine._speech(tmp_path, part, lang, attempts=1)
        assert sent[-1] == part


@pytest.mark.parametrize("mode", ["expand", "native"])
def test_phone_and_identifiers_are_not_cardinals(mode):
    assert prepare_spoken("拨打911报警，致电12345，航班号为007。", number_mode=mode) == (
        "拨打九一一报警，致电一二三四五，航班号为零零七。")
    assert prepare_spoken("报警电话是110，编号20261227。", number_mode=mode) == (
        "报警电话是一一零，编号二零二六一二二七。")
    assert prepare_spoken("热线电话：12345。", number_mode=mode) == "热线电话，一二三四五。"
    assert prepare_spoken("911报警电话。", number_mode=mode) == "九一一报警电话。"
    assert prepare_spoken("请拨打911后等待，致电12345问询。", number_mode=mode) == (
        "请拨打九一一后等待，致电一二三四五问询。")


def test_number_context_never_changes_ordinary_counts():
    assert prepare_spoken("911人拨打了110次电话，120名志愿者，热线接听12345次。") == (
        "九百一十一人拨打了一百一十次电话，一百二十名志愿者，热线接听一万二千三百四十五次。")
    assert prepare_spoken("拨打911报警。", {"911": "九幺幺"}) == "拨打九幺幺报警。"
    assert prepare_spoken("编号123.45，编号12万元，号码12345678元。") == (
        "编号一百二十三点四五，编号十二万元，号码一千二百三十四万五千六百七十八元。")
    assert prepare_spoken("2名乘客和2人获救，2小时内收到2万份，使用超2亿次。") == (
        "两名乘客和两人获救，两小时内收到两万份，使用超两亿次。")
    assert prepare_spoken("第2名、第2家、12人、2月2日、2.2%、1.2万、2倍、22万、2号线。") == (
        "第二名，第二家，十二人，二月二日，百分之二点二，一点二万，二倍，二十二万，二号线。")
    assert prepare_spoken("2名乘客和2人获救。", number_mode="native") == "2名乘客和2人获救。"
    assert prepare_spoken("拨打 911 报警，拨打123,456次，接听120次。") == (
        "拨打九一一报警，拨打十二万三千四百五十六次，接听一百二十次。")
    assert prepare_spoken("第 2 名、2次元、2次方、2人民币。") == "第二名，二次元，二次方，二人民币。"
    assert prepare_spoken("A2个人版，2万户、2座桥、2千人，第2个。") == (
        "A二个人版，两万户，两座桥，两千人，第二个。")


@pytest.mark.parametrize("mode", ["expand", "native"])
def test_date_stamps_need_a_calendar_context_and_valid_day(mode):
    assert prepare_spoken("《策略聚焦20261227——2026年年度复盘》。", number_mode=mode) == (
        "策略聚焦二零二六年十二月二十七日，二零二六年度复盘。")
    assert prepare_spoken("截至20240229，见20261227日报。", number_mode=mode) == (
        "截至二零二四年二月二十九日，见二零二六年十二月二十七日的日报。")
    for text in ("截至20260229，", "截至20260431。", "成交20261227股", "编号20261227",
                 "截至20261227人", "金额20261227元", "型号X20261227", "202612271234"):
        assert "十二月二十七日" not in prepare_spoken(text, number_mode=mode)
    assert "二月二十九日" not in prepare_spoken("截至20260229。", number_mode=mode)
    assert "四月三十一日" not in prepare_spoken("截至20260431。", number_mode=mode)
    assert "十二月二十七日" not in prepare_spoken("编号20261227发布。", number_mode=mode)
    assert prepare_spoken("日期：20261227。", number_mode=mode) == "日期，二零二六年十二月二十七日。"


def test_clock_range_does_not_sound_like_a_count_or_a_score():
    assert prepare_spoken("机场于27日6时至12时停航6小时。") == "机场于二十七日六点到十二点停航六小时。"
    assert prepare_spoken("06:00–12:00，6时30分到12时，比分10:12。") == (
        "六点到十二点，六点三十分到十二点，比分十比十二。")
    assert prepare_spoken("历时6至12小时，时长6小时至12小时。") == (
        "历时六至十二小时，时长六小时至十二小时。")
    assert prepare_spoken("06:05—12:30，6时05分至12时30分。") == (
        "六点零五分到十二点三十分，六点零五分到十二点三十分。")
    assert prepare_spoken("2时00分至12时，02:00到12:00。") == "两点到十二点，两点到十二点。"


def test_numbers_and_distinct_denominators():
    assert prepare_spoken("占比从2022年26.66%降至2025年10.66%。") == (
        "占比从二零二二年的百分之二十六点六六，降至二零二五年的百分之十点六六。")
    assert prepare_spoken("税率从20%–45%上调至24%–49%。") == (
        "税率从百分之二十到百分之四十五，上调至百分之二十四到百分之四十九。")
    assert prepare_spoken("95.6%的建议符合标准，82.6%的对话发生变化。") == (
        "百分之九十五点六的建议符合标准，百分之八十二点六的对话发生变化。")


def test_kokoro_word_boundaries_are_targeted_and_idempotent():
    source = "韩国人工智能作弊风波，人工智能游戏，借人工智能与社交工程。人工智能医疗。"
    result = "韩国 人工智能 作弊风波，人工智能 游戏，借 人工智能 与社交工程。人工智能医疗。"
    assert kokoro_zh_input(source) == kokoro_zh_input(result) == result
    assert prepare_spoken("使用AI智能体，推进AI项目。") == "使用智能体，推进人工智能项目。"
    assert prepare_spoken("使用 AI 智能体。") == "使用智能体。"
    assert prepare_spoken("使用AI智能体。", {"AI": "爱爱"}) == "使用爱爱智能体。"
    assert prepare_spoken("使用AI智能体。", {"AI智能体": "代理程序"}) == "使用代理程序。"
    assert kokoro_zh_input("二零二六年度，二零二六年初，二零二六年底，二零二六年十二月。") == (
        "二零二六年度，二零二六年初，二零二六年底，二零二六年十二月。")
    assert kokoro_zh_input("新加坡二零二六年政坛动荡，核查自二零二三年已停止。") == (
        "新加坡二零二六年 政坛动荡，核查自二零二三年 已停止。")


def test_repeated_units_with_nearby_lookalikes():
    assert prepare_spoken("7人人送医，第二家家具备资质的企业，盈亏比1.71倍倍。") == (
        "七人送医，第二家具备资质的企业，盈亏比一点七一倍。")
    assert prepare_spoken("2026年年度报告，2026年年初，人人有责，三家家电企业，第二家家具店。") == (
        "二零二六年度报告，二零二六年年初，人人有责，三家家电企业，第二家家具店。")


@pytest.mark.parametrize("term", [
    "二零二六年十二月二十八日星期一", "十二月二十七日", "六点到十二点",
    "百分之二十六点六六", "一点七一倍", "七点四五万亿元", "两万名", "三百六十次",
    "三十一名", "人工智能", "二零二七年第二季度", "二零二六年度", "六点零五分", "六时二十分",
    "二零二七年 第二季度", "百分之二十到百分之四十五",
])
def test_protect_whole_dates_quantities_and_terms_even_on_forced_cut(term):
    for offset in range(1, len(term)):
        text = "甲" * (60 - offset) + term + "已经公布。"
        pieces = speech_chunks(text, 60)
        assert "".join(pieces) == text
        assert term in pieces[1]
    for variant in variants("这是" + term + "的后续进展，稍后公布。", 4, []):
        assert term in variant


def test_short_sentence_boundary_beats_forcing_a_cut_inside_the_next_sentence():
    text = "最新消息。" + "甲" * 57 + "。"
    assert speech_chunks(text, 60) == ["最新消息。", "甲" * 57 + "。"]
    for text in ("甲" * 60 + "。", "甲" * 60 + "，随后公布。"):
        pieces = speech_chunks(text, 60)
        assert "".join(pieces) == text
        assert not any(piece[0] in "。，" for piece in pieces)


def test_builtin_asr_anchors_and_retry_protect_the_term_without_model_hints():
    text = "韩国人工智能项目"
    words = [{"word": ch, "start": i * .18, "end": i * .18 + .06} for i, ch in enumerate(text)]
    gap = [(round(.79 * podcast_audio.RATE), round(.90 * podcast_audio.RATE))]
    assert analyze(text, words, [], gap, podcast_audio.RATE, 1.23)[0] == gap
    assert next(variants(text, 5, [])) == "韩国人工智能 项目"
    assert not analyze("韩国人工智，能项目", words, [], gap, podcast_audio.RATE, 1.23)[0]
    assert analyze("拨打九一一报警", [{"word": "拨打", "start": 0., "end": .25},
                   {"word": "911", "start": .3, "end": .7},
                   {"word": "报警", "start": .8, "end": 1.1}], [], [], podcast_audio.RATE, 1.23)[0] == []
    assert analyze("两名乘客", [{"word": "2名乘客"}], [], [], podcast_audio.RATE, 1.23)[2] == 1


def test_tuning_gets_the_same_weekday_text_as_synthesis(monkeypatch, tmp_path):
    audio = podcast_audio.PodcastAudio(tmp_path, {}, {"model": "kokoro", "lang_code": "z"})
    audio.enable_review({})
    intro = compose({}, {}, {}, date(2026, 12, 28), {})[0][1]
    text = podcast_audio._speech_parts(intro)[0]

    def capture(directory, scratch, actual, path, hints, stats, cue_times):
        assert actual == text.replace("日，星期", "日星期")
        for variant in variants(actual, actual.index("期"), hints):
            assert "二零二六年十二月二十八日星期一。" in variant
        return path

    monkeypatch.setattr(audio, "_tune_clip", capture)
    assert audio._review_timing(tmp_path, tmp_path, text, "clip", {}) == "clip"


@pytest.mark.parametrize("mode,number", [("expand", "两名"), ("native", "2名")])
def test_model_hints_follow_only_the_rendered_copy_and_lexicon(mode, number):
    event = {"event_id": "article-1", "headline": "2名乘客参与AI项目", "primary_category": "A",
             "summary": "乘客向主管部门提交申请。", "score": 90, "position": 1}
    ordered = queues({"events": [event]})
    hints = {"article-1": ["AI项目", "2名乘客", "未收录的说法"]}
    args = ordered, {"A": 1}, {}, date(2026, 12, 28)
    story = compose(*args, {}, phrasing=hints, number_mode=mode)[0][-2]
    assert story["phrasing"] == ["人工智能项目", number + "乘客"]
    assert "未收录" not in story["spoken"]
    actual = kokoro_zh_input(story["spoken"])
    assert "人工智能 项目" in [actual[a:b] for a, b in protected_spans(actual, story["phrasing"])]
    assert compose(*args, {"AI": "智能技术"}, phrasing=hints)[0][-2]["phrasing"][0] == "智能技术项目"
    assert "phrasing" not in compose(*args, {})[0][-2]


def test_editor_removes_only_verbatim_repeated_lead_and_keeps_new_detail():
    title = "直播电商头部主播集体退场，店播占比上升"
    event = {"event_id": "article-1", "headline": title, "primary_category": "A",
             "summary": "直播电商头部主播集体退场。平台调整了推荐策略。", "score": 90, "position": 1}
    ordered = queues({"events": [event]})
    for script in ({}, {"article-1": event["summary"]}):
        segments, _ = compose(ordered, {"A": 1}, script, date(2026, 12, 28), {})
        assert segments[-2]["text"] == title + "。平台调整了推荐策略。"
    qualified = "平台否认直播电商头部主播集体退场。调查仍在进行。"
    segments, _ = compose(ordered, {"A": 1}, {"article-1": qualified}, date(2026, 12, 28), {})
    assert segments[-2]["text"] == title + "。" + qualified


@pytest.mark.parametrize("title,lead", [
    ("市监局全面检查沿街商户", "市监局对沿街商户开展全面检查"),
    ("港务局对北岸码头实施临时管制", "港务局临时管制北岸码头"),
    ("研究团队宣布复核试验数据", "研究团队宣布对试验数据进行复核"),
])
def test_fronted_object_does_not_repeat_the_whole_headline_in_a_new_word_order(title, lead):
    rest = "，并公布了后续安排。原定时间不变。"
    event = dict(event_id="e", headline=title, summary=lead + rest, score=90, position=1, primary_category="A")
    for script in ({}, {"e": event["summary"]}):
        segments, _ = compose(queues({"events": [event]}), {"A": 1}, script, date(2026, 12, 29), {})
        assert segments[-2]["text"] == title + rest


@pytest.mark.parametrize("lead", [
    "市监局否认对沿街商户开展全面检查", "市监局计划对沿街商户开展全面检查",
    "市监局对部分沿街商户开展全面检查", "市监局对沿街商户开展全面检查后发布通报",
    "市监局对12家沿街商户开展全面检查", "沿街商户对市监局开展全面检查",
    "市监局对沿街商户开展全面检查？",
])
def test_first_clause_retains_changed_scope_role_time_and_attribution(lead):
    from podcast_script import _with_title

    title = "市监局全面检查沿街商户"
    body = lead if lead.endswith("？") else lead + "。"
    assert _with_title(title, body) == title + "。" + body


def test_preview_is_offline_by_default_and_has_a_separate_control(monkeypatch, capsys):
    monkeypatch.setattr(podcast_audio, "synthesize", lambda *_: pytest.fail("unexpected TTS request"))
    monkeypatch.setattr(sys, "argv", ["preview", "--day", "2026-12-29", "--weekday-control"])
    preview_podcast_speech.main()
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0].endswith("十二月二十九日星期二。")
    assert lines[-1].endswith(" 星期二。")
    assert "拨打九一一报警" in lines[2]
    assert "十二月二十七日" in lines[6]
    assert "二千零二十六万" not in "".join(lines)
    assert all("授权" not in line and "http" not in line for line in lines)


def test_preview_rejects_incomplete_arguments_and_existing_files(tmp_path, monkeypatch):
    path = tmp_path / "preview.mp3"
    path.write_bytes(b"existing")
    for args in (["--tts-config", "config.json"], ["--output", str(path)],
                 ["--output", str(path), "--tts-config", "config.json"]):
        monkeypatch.setattr(sys, "argv", ["preview", *args])
        with pytest.raises(SystemExit) as error:
            preview_podcast_speech.main()
        assert error.value.code == 2
        assert path.read_bytes() == b"existing"
