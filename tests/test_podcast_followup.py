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
    assert review(data, [dict(proposal, ids=[True, 2])])[0] is data
    for row, day in zip(data["events"], ["2026-12-23", "2026-12-24"]):
        row["event_time"] = day
    assert review(data, [proposal])[0] is data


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
def test_only_isolated_groups_trim_internal_pause(tmp_path, speed):
    audio = PodcastAudio(tmp_path, {}, {"speed": speed, "lang_code": "z", "model": "kokoro"})
    raw = gap_file(tmp_path / "input.wav")
    original = raw.read_bytes()
    stats = dict(candidates=0, shortened=0)
    assert audio._review_timing(tmp_path, tmp_path, "前一句。后一句。", raw, stats) == raw
    corrected = audio._review_timing(tmp_path, tmp_path, prepare_spoken("58.8公顷"), raw, stats)
    assert raw.read_bytes() == original and len(_quiet_intervals(raw, speed)) == 1
    assert .08 <= _duration(corrected) - 2/3 <= .14
    assert stats["shortened"] == 1


def test_optional_resynthesis_fails_open_and_is_not_repeated(tmp_path, monkeypatch):
    audio = PodcastAudio(tmp_path, {}, {"speed": 1.23, "lang_code": "z", "model": "kokoro"})
    raw = gap_file(tmp_path / "input.wav")
    calls = []

    def fail(directory, text, attempts):
        calls.append((text, attempts))
        raise AudioError("voice error")

    monkeypatch.setattr(audio, "_speech", fail)
    stats = dict(candidates=0, fallbacks=0)
    for _ in range(2):
        assert audio._review_timing(tmp_path, tmp_path, "中国机器人实验室加速癌症药物筛选。", raw, stats) == raw
    assert calls == [("中国机器人实验室，加速癌症药物筛选。", 1)]


def test_unit_rejected_by_provider_reverts_to_original_group(tmp_path, monkeypatch):
    cfg = {"speed": 1.23, "lang_code": "z", "model": "kokoro"}
    audio = PodcastAudio(tmp_path, {}, cfg)
    attempts = []

    def synth(directory, text, lang):
        attempts.append(text)
        if text == "五十八点八公顷":
            raise AudioError("short utterance")
        return tmp_path / "voice.wav"

    monkeypatch.setattr(audio, "_speech", synth)
    segment = {"key": "article-1", "spoken": "规划总面积达到五十八点八公顷的建设用地。"}
    paths = audio.segments(tmp_path, [segment], lambda *_: None)
    assert segment["plain_split"] and attempts[-1] == segment["spoken"]
    assert paths == {"article-1": [tmp_path / "voice.wav"]}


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
