"""Mandarin reading rules and streaming boundaries, independent of AI availability."""
from io import BytesIO

import pytest

from speech_rules import reading_text
from tts_audio import MP3Stream
from tts_preparation import _apply_edits, _windows, reading_segments, synthesis_parts


@pytest.mark.parametrize("source, expected", [
    ("比去年的2.8%略有回升。", "比去年的百分之二点八略有回升。"),
    ("增长３．２％，下降-1.6‰。", "增长百分之三点二，下降负千分之一点六。"),
    ("日期2026-12-27，10:30见，比分3:2。", "日期二零二六年十二月二十七日，十点三十分见，比分三比二。"),
    ("计划投入1.2亿美元，另加USD 5万。", "计划投入一点二亿美元，另加五万美元。"),
    ("比分为10:12，比赛于10:12结束。", "比分为十比十二，比赛于十点十二分结束。"),
    ("时速350km/h，气温-5°C。", "时速三百五十公里每小时，气温负五摄氏度。"),
    ("使用OpenAI的API和GPU，版本v6.3.1。", "使用OpenAI的A P I和G P U，版本v 六点三点一。"),
    ("请在3/4前提交，支持输入/输出。", "请在3/4前提交，支持输入/输出。"),
    ("Revenue grew 2.8% in 2026.", "Revenue grew 2.8% in 2026."),
])
def test_reading_does_not_rewrite_article(source, expected):
    assert reading_text(source) == expected


@pytest.mark.parametrize("token", [
    "2.8%略有回升", "负百分之二点八略有回升", "1.25亿美元", "1,200.5 km/h",
    "v6.3.1", "GPT-4.1", "2026-12-27", "10:30", "OpenAI", "G P U",
])
def test_boundaries_preserve_entire_tokens(token):
    for limit in (100, 150):
        for offset in range(1, len(token)):
            text = "甲" * (limit - offset) + token + "乙" * 300
            parts = synthesis_parts(text) if limit == 100 else [part for part, _ in reading_segments(text)]
            assert text == "".join(parts)
            assert all(part.strip() for part in parts)
            assert any(token in part for part in parts)


def test_ai_cannot_change_number_or_break_units():
    source = "投资一点二亿美元，增幅2.8%。"
    edits = [
        {"segment": 0, "kind": "pause", "original": "二亿美元", "after": 1},
        {"segment": 0, "kind": "reading", "original": "2.8%", "spoken": "2.8%美元"},
    ]
    assert _apply_edits(source, _windows(source), edits) == source


def test_stream_only_drops_unpublished_trailing_zero_granules():
    output = BytesIO()
    published = []
    audio = MP3Stream(output, 100000, published.append)
    silent = b"\xff\xfb\x90\xc0" + bytes(413)
    voiced = silent[:6] + b"\x10" + silent[7:]
    audio.start_segment(0.12)
    audio.write(voiced + silent * 12)
    assert published[-1] == len(silent) * 5
    audio.write(voiced + silent * 12)
    audio.finish_segment()
    assert output.getvalue() == voiced + silent * 12 + voiced + silent * 4
    assert published[-1] == output.tell()
