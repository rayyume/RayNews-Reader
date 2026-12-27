"""Regression cases for the 261227 podcast and older finalized digests."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
import wave

import pytest

from podcast_audio import AudioError, PodcastAudio, RATE, _duration, _quiet_intervals
from podcast_preparation import broadcast_phrases, prepare_spoken, speech_chunks
from podcast_review import review_snapshot
from podcast_script import compose, digest_headlines_by_section, episode_summary, queues


def snapshot():
    return {"categories": {"A": "政经", "B": "科技"}, "event_ids": ["article-1", "article-2"],
            "events": [
                {"event_id": "article-1", "primary_category": "A", "position": 1, "score": 90,
                 "headline": "乍得军方通报乍得湖地区袭击", "summary": "军方称袭击发生在边境地区。",
                 "sources": [{"media": "甲报"}], "facts": []},
                {"event_id": "article-2", "primary_category": "B", "position": 2, "score": 80,
                 "headline": "乍得湖地区袭击后军方反击", "summary": "军方称交火仍在继续。",
                 "sources": [{"media": "乙报"}], "facts": []},
            ]}


def story(event, body, shorten=False):
    data = snapshot()
    data["events"] = [event]
    segments, selected = compose(queues(data), {"A": 1}, {"article-1": body}, date(2026, 12, 27), {},
                                 {"article-1"} if shorten else set())
    return segments[-2]["text"], selected[0]


@pytest.mark.parametrize("body,shorten,method", [
    ("工程已经启动。", False, "strict"), ("共有3人参与。", False, "lenient"),
    ("", False, "source"), ("工程已经启动。", True, "shortened"),
])
def test_title_always_read_once(body, shorten, method):
    event = snapshot()["events"][0]
    event.update(headline="上海公布地铁建设方案", summary="共有3人参与。")
    text, selected = story(event, body, shorten)
    assert text.startswith(event["headline"] + "。") and text.count(event["headline"]) == 1
    assert selected["copy_method"] == method and selected["title_coverage"] == 1


def test_repeated_title_preserves_new_details_and_qualifications():
    event = snapshot()["events"][0]
    event.update(headline="新线是否通车？", summary="目前尚无通车时间表。")
    text, _ = story(event, "新线是否通车？目前尚无通车时间表。")
    assert text == "新线是否通车？目前尚无通车时间表。"
    event.update(headline="English", standard_title="市府否认新线已通车")
    assert story(event, "")[0] == "市府否认新线已通车。目前尚无通车时间表。"
    event.pop("headline")
    assert story(event, "目前尚无通车时间表。")[0].startswith(event["standard_title"])


def test_summary_uses_real_headlines_without_ai_or_with_invalid_output():
    data = snapshot()
    sections = digest_headlines_by_section(data)
    for summaries in ({}, {"article-1": "内容" * 30, "article-2": "其余见当日日报"}):
        result = episode_summary("2026-12-26", sections, summaries)
        assert all(e["headline"] in result for e in data["events"])
        assert "其余见" not in result
    for s in sections.values():
        s["headlines"] = {str(i): "关于全球投资市场的最新进展" * 5 + str(i) for i in range(20)}
    result = episode_summary("2026-12-26", sections, {})
    assert "【政经】" in result and "【科技】" in result and len(result) <= 600


def review(data, proposals):
    return review_snapshot(data, lambda: SimpleNamespace(review_digest_selection=lambda payload: proposals))


def test_legacy_edition_can_merge_across_sections_without_changing_digest():
    data = snapshot()
    for i, row in enumerate(data["events"]):
        row["facts"] = [{"key": "f1", "kind": "number", "value": str(i+1), "unit": ("人", "家")[i],
                         "display": ("1人", "2家")[i], "status": "reported"}]
    original = deepcopy(data)
    result, audit = review(data, [{"ids": [2, 1], "relation": "complementary"}])
    assert data == original and result["event_ids"] == ["article-1"]
    event, = result["events"]
    assert audit["merges"] == 1 and len(event["sources"]) == 2
    assert (audit["before"], audit["after"]) == (2, 1)
    assert audit["groups"][0]["headlines"] == {r["event_id"]: r["headline"] for r in data["events"]}
    assert [f["key"] for f in event["facts"]] == ["f1", "f2"]
    assert event["supplements"][0]["summary"] in story(event, "")[0]
    assert event["merged_event_ids"] == ["article-2"]


def test_edition_review_skips_unrelated_repeats_and_rejects_conflicts():
    data = snapshot()
    data["editorial_review"] = [{"state": "complete"}]
    data["events"][1].update(headline="科技公司发表新研究", summary="开发团队正在测试。")
    assert review_snapshot(data, lambda: pytest.fail("unexpected full review"))[1]["candidates"] == 0
    data = snapshot()
    assert review_snapshot(data, lambda: 1/0)[0] is data
    proposal = {"ids": [1, 2], "relation": "duplicate"}
    assert review(data, [proposal, proposal])[0] is data
    assert review(data, [proposal, proposal])[1]["rejection_reasons"] == {"invalid_or_overlapping": 2}
    assert review(data, [dict(proposal, ids=[True, 2])])[0] is data
    for row, day in zip(data["events"], ["2026-12-23", "2026-12-24"]):
        row["event_time"] = day
    assert review(data, [proposal])[0] is data
    assert review(data, [proposal])[1]["rejection_reasons"] == {"different_time": 1}


@pytest.mark.parametrize("word", ["五十八点八公顷", "过去二十四小时", "北京地铁二十二号线",
                                  "加速癌症药物筛选", "G L P 一", "全国社会保障基金境内投资管理办法"])
def test_protected_group_survives_every_forced_cut(word):
    for offset in range(1, len(word)):
        text = "甲" * (60-offset) + word + "后续进展。"
        assert any(word in p for p in speech_chunks(text, 60))
        assert any(word in p.text for p in broadcast_phrases(text, 60))


def gap_file(path):
    tone = b"\xe8\x03" * (RATE // 3)
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        out.writeframes(tone + bytes(RATE) + tone)
    return path


@pytest.mark.parametrize("speed", [1., 1.23, 1.3])
def test_isolated_groups_trim_internal_pause_but_sentence_breaks_remain(tmp_path, speed):
    audio = PodcastAudio(tmp_path, {}, {"speed": speed, "lang_code": "z", "model": "kokoro"})
    raw = gap_file(tmp_path / "input.wav")
    original = raw.read_bytes()
    stats = dict(candidates=0, shortened=0)
    assert audio._review_timing(tmp_path, tmp_path, "前一句。后一句。", raw, stats) == raw
    corrected = audio._review_timing(tmp_path, tmp_path, prepare_spoken("58.8公顷"), raw, stats)
    assert raw.read_bytes() == original and len(_quiet_intervals(raw, speed)) == 1
    assert .08 <= _duration(corrected) - 2/3 <= .14
    assert stats["shortened"] == 1


@pytest.mark.parametrize("text", ["报告评估了多家企业在中国的业务。", "居民要求叫停原高尔夫球场建设。",
                                  "经营范围涵盖人工智能基础资源。", "二零二六年前三季度。"])
def test_sentence_interior_silence_without_resynthesis(tmp_path, monkeypatch, text):
    audio = PodcastAudio(tmp_path, {}, {"speed": 1.23, "lang_code": "z", "model": "kokoro"})
    raw = gap_file(tmp_path / "input.wav")
    monkeypatch.setattr(audio, "_speech", lambda *a, **k: pytest.fail("unexpected new synthesis"))
    stats = dict(candidates=0, shortened=0)
    result = audio._review_timing(tmp_path, tmp_path, text, raw, stats)
    assert .09 <= _duration(result) - 2/3 <= .11
    assert stats["shortened"] == 1


def test_intro_preserves_comma_and_shortens_only_extra_pause(tmp_path):
    audio = PodcastAudio(tmp_path, {}, {"speed": 1.23, "lang_code": "z", "model": "kokoro"})
    raw = tmp_path / "intro.wav"
    tone = b"\xe8\x03" * RATE
    with wave.open(str(raw), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        out.writeframes(tone + bytes(RATE // 2) + tone + bytes(RATE) + tone)
    text = "接下来一起回顾过去二十四小时全球新闻资讯，听听过去一天发生了什么。"
    stats = dict(candidates=0, shortened=0)
    result = audio._review_timing(tmp_path, tmp_path, text, raw, stats)
    assert stats["shortened"] == 1
    assert 3.59 <= _duration(result) <= 3.61
    assert len(_quiet_intervals(result, 1.23)) == 1
    assert _duration(raw) == 3.75


def test_broadcast_units_and_financial_pronunciation():
    text = "连续4年年每年受训14天天，5项项补偿措施。连续第三年年保持，2026年年前三季度。"
    assert prepare_spoken(text) == "连续四年每年受训十四天，五项补偿措施。连续第三年保持，二零二六年前三季度。"
    assert prepare_spoken("连续4年年，每年14天天。") == "连续四年，每年十四天。"
    assert prepare_spoken("28.6万名，3.6万亿参数。") == "二十八万六千名，三万六千亿参数。"
    assert prepare_spoken("2021–2024款汽车，取消发卡与受理。") == "二零二一到二零二四款汽车，取消发行卡片与受理。"
    keep = "三项项目，五天天气，年年增长，人人受益，二零二六年年初，头上的发卡。"
    assert prepare_spoken(keep) == keep


def test_ai_reviews_low_overlap_when_specific_place_and_count_match():
    data = snapshot()
    data["editorial_review"] = [{"state": "complete"}]
    a, b = data["events"]
    a.update(headline="军方发布边境遇袭通报", summary="乍得湖地区发生交火，56名士兵阵亡，逾百人受伤。")
    b.update(headline="武装人员发动跨境突袭", summary="靠近尼日尔的乍得湖地区有56名军人死亡，另有145人送医。")
    assert review(data, [])[0] is data
    result, audit = review(data, [{"ids": [1, 2], "relation": "complementary"}])
    assert audit["candidates"] == 2 and audit["merges"] == 1
    assert result["events"][0]["supplements"][0]["summary"] == b["summary"]


def test_unit_split_only_after_provider_rejects_complete_phrase(tmp_path, monkeypatch):
    cfg = {"speed": 1.23, "lang_code": "z", "model": "kokoro"}
    audio = PodcastAudio(tmp_path, {}, cfg)
    attempts = []

    def synth(directory, text, lang):
        attempts.append(text)
        if text == segment["spoken"]:
            raise AudioError("rejected utterance")
        return tmp_path / "voice.wav"

    monkeypatch.setattr(audio, "_speech", synth)
    segment = {"key": "article-1", "spoken": "规划总面积达到五十八点八公顷的建设用地。"}
    paths = audio.segments(tmp_path, [segment], lambda *_: None)
    assert segment["unit_retry"] and attempts[0] == segment["spoken"]
    assert "五十八点八公顷" in attempts[1:]
    assert paths == {"article-1": [tmp_path / "voice.wav"] * 3}


def test_no_chinese_copy_does_not_restore_rejected_title():
    event = snapshot()["events"][0]
    event.update(no_chinese_copy=True, standard_title="不应回填的标题")
    segments, selected = compose(queues({"events": [event]}), {"A": 1}, {}, date(2026, 12, 27), {})
    assert not selected and not any(part["key"] == "article-1" for part in segments)


def test_same_subject_different_progress_or_quantity_stays_separate():
    data = snapshot()
    for i, row in enumerate(data["events"]):
        row["facts"] = [{"key": "f1", "unit": "人", "value": str(i+1), "kind": "number", "status": "reported"}]
    proposal = [{"ids": [1, 2], "relation": "duplicate"}]
    assert review(data, proposal)[0] is data
    data = snapshot()
    data["events"][1].update(headline="新的地铁开通试运行", summary="建设历时五年。")
    assert review(data, proposal)[0] is data


def test_repeated_candidate_on_reviewed_digest_retains_evidence():
    data = snapshot()
    data["editorial_review"] = [{"state": "complete"}]
    data["events"][1]["summary"] = "军方称袭击发生在边境地区。交火仍在继续。"
    result, audit = review(data, [{"ids": [1, 2], "relation": "complementary"}])
    assert audit["candidates"] == 2 and audit["merges"] == 1
    assert len(result["events"][0]["sources"]) == 2


@pytest.mark.parametrize("detail,merged", [
    ("145人受伤", True), ("100人受伤", False), ("80人受伤", False),
    ("145人失踪", False), ("不足145人受伤", False),
])
def test_review_does_not_confuse_lower_bound_with_exact_count(detail, merged):
    from digest_facts import article_facts

    data = snapshot()
    for row, count in zip(data["events"], ["逾百人受伤", detail]):
        row["headline"] = "乍得湖袭击造成56人死亡，" + count
        row["facts"] = article_facts({"id": row["position"], "title": row["headline"]})
    original = deepcopy(data)
    result, audit = review(data, [{"ids": [1, 2], "relation": "complementary"}])
    assert data == original
    assert audit["merges"] == int(merged)
    if merged:
        event, = result["events"]
        assert {f["value"] for f in event["facts"]} == {"56", "145"}
        assert event["headline"] == data["events"][0]["headline"]


def test_kokoro_soft_boundary_only_at_end_of_term(tmp_path, monkeypatch):
    cfg = {"speed": 1.23, "lang_code": "z", "model": "kokoro"}
    audio = PodcastAudio(tmp_path, {}, cfg)
    calls = []

    def capture(config, text, target):
        calls.append(text)
        raise AudioError("stop after capturing input")

    monkeypatch.setattr("podcast_audio.synthesize", capture)
    for lang in ("z", "a"):
        with pytest.raises(AudioError):
            audio._speech(tmp_path, "二零二六年前三季度，人工智能医疗与人工智能。", lang, attempts=1)
    assert calls[0] == "二零二六年 前三季度，人工智能医疗与人工智能。"
    assert all(text == "二零二六年前三季度，人工智能医疗与人工智能。" for text in calls[1:])


def test_keep_percentage_with_predicate_and_preserve_brief_breath(tmp_path):
    import podcast_audio
    text = "该地区经济增长率达到百分之二点八略有回升。"
    assert podcast_audio._speech_parts({"key": "article-1", "spoken": text}) == [text]
    audio = PodcastAudio(tmp_path, {}, {"speed": 1.23, "lang_code": "z", "model": "kokoro"})
    raw = tmp_path / "breath.wav"
    with wave.open(str(raw), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        tone = b"\xe8\x03" * RATE
        out.writeframes(tone + bytes(2 * RATE * 15 // 100) + tone)
    assert audio._review_timing(tmp_path, tmp_path, text, raw, dict(candidates=0, shortened=0)) == raw
