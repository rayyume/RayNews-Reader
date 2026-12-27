"""Prepare a factual Chinese voice script for a plain-text TTS engine."""

from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

from digest_facts import normalize_repeated_units
from tts_service import _plain_line
from speech_rules import (
    PROTECTED_NAME, _ALIASES, _CURRENCIES, _DATE, _DIGITS, _DIGIT_MAP, _NUMBER, _SIGNED, _TIME,
    _UNITS, _date, _number, _ratio, _time,
)

_STOP = re.compile(r"[。！？!?]|\.(?=\s|$)")
_CLAUSE = re.compile(r"[，、；：]")
_FINAL = "。！？!?.,，、；："


def _lexicon(text: str, aliases: dict[str, str]) -> str:
    entries = {**_ALIASES, **aliases}
    text = re.sub(r"(?<![A-Za-z])ray ?news(?![A-Za-z])",
                  lambda match: "Ray News" if " " in match[0] else "RayNews", text, flags=re.I)
    parts = []
    for key in sorted(entries, key=len, reverse=True):
        escaped = re.escape(key)
        left = r"(?<![A-Za-z])" if key[0].isascii() and key[0].isalnum() else ""
        right = r"(?![A-Za-z])" if key[-1].isascii() and key[-1].isalnum() else ""
        parts.append(left + escaped + right)
    return re.sub("|".join(parts), lambda match: entries[match[0]], text)


_DECIMAL = rf"[正负]?(?:[百千万]分之)?[{_DIGITS}十百千万亿]+点[{_DIGITS}]+"
_MEASURE = r"(?:个百分点|个基点|(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元)|公里|千克|吉瓦|摄氏度|公顷|平方米|平方公里|号线)"
_CHANGE = r"(?:回升|回落|上升|下降|上涨|下跌|增长|减少|提高|降低|提升|下调|上调|增加|下滑|扩大|收窄|升|降)"


def _decimal_phrasing(text: str) -> str:
    # Give Kokoro a phrase boundary after the entire baseline, never inside it.
    baseline = rf"{_DECIMAL}{_MEASURE}?"
    text = re.sub(
        rf"(?<![同环对相占比])(?:比|较)((?:(?:[{_DIGITS}]{{4}}年|去年|上年|前年|上月|上季度)(?:同期)?的)?{baseline})"
        rf"(?=(?:略有|有所|略微|小幅|大幅|明显|进一步)?{_CHANGE})",
        r"与\1相比，", text,
    )
    return re.sub(
        rf"((?:从|由)(?:原来的)?{baseline})(?=(?:逐步|进一步)?{_CHANGE}(?:到|至|为))",
        r"\1，", text,
    )


def _large_amount(m: re.Match) -> str:
    # One decimal place is exactly thousands of the next smaller unit.
    scale = {"万": "", "亿": "万", "万亿": "亿"}[m[3]]
    digit = "两" if m[2] == "2" else m[2].translate(_DIGIT_MAP)
    return _number(m[1]) + m[3][0] + digit + "千" + scale


def prepare_spoken(text: str, aliases: dict[str, str] | None = None, *, number_mode="expand") -> str:
    """Expand written notation while keeping the validated editorial transcript intact."""
    text = re.sub(r"(?m)^\s*(?:[0-9]{1,3}[.)、]|[-•])\s+", "", text)
    text = unicodedata.normalize("NFKC", _plain_line(text))
    if "API" not in (aliases or {}):
        text = re.sub(r"(?<![A-Za-z])API\s*(?=价格|定价|费用|费率)", "接口调用", text)
    if "token" not in (aliases or {}) and re.search(r"模型|接口调用|推理|大语言|OpenAI|GPT", text):
        text = re.sub(r"每\s*(?:一)?百万\s*tokens?(?![A-Za-z])", "每一百万个词元", text, flags=re.I)
    text = _lexicon(text, aliases or {})
    text = normalize_repeated_units(text)
    text = re.sub(r"(歼|轰|运|直|歼轰)[-‐‑](?=\d)", r"\1", text)
    text = _DATE.sub(_date, text)
    text = re.sub(r"(?<![\d.])((?:19|20)\d{2})(?=\s*(?:财)?年)", lambda m: m[1].translate(_DIGIT_MAP), text)
    text = re.sub(r"(?<![\d.])((?:19|20)\d{2})(?:\s*[-–—~至到]\s*((?:19|20)\d{2}))?(?=\s*款)",
                  lambda m: m[1].translate(_DIGIT_MAP) + ("到" + m[2].translate(_DIGIT_MAP) if m[2] else ""), text)
    if "发卡" not in (aliases or {}):
        text = re.sub(r"发卡(?=与受理|和受理)", "发行卡片", text)
        text = re.sub(r"发卡(?=机构|银行|业务)", "卡片发行", text)
    text = _TIME.sub(_time, text)
    text = re.sub(rf"({_SIGNED})\s*[%‰‱]?\s*[-–—~至到]\s*({_SIGNED})\s*([%‰‱])",
                  lambda m: f"{_ratio(m[1], m[3])}到{_ratio(m[2], m[3])}", text)
    text = re.sub(rf"({_SIGNED})\s*([%‰‱])", lambda m: _ratio(m[1], m[2]), text)
    if number_mode == "expand":
        text = re.sub(
            r"(?<!\d,)(?<![\d.到至~–—-])([1-9][0-9]{0,3})\.([1-9])\s*(万亿|亿|万)"
            r"(?=(?:名|人|个?参数|个?词元)(?!\s*[到至~–—-]))",
            _large_amount, text,
        )
        text = re.sub(
            r"(?<!\d,)(?<![\d.到至~–—-])([1-9][0-9]{0,3})\.([1-9])\s*(万亿|亿)"
            r"(?=(?:美元|港元|日元|欧元|英镑|元)(?!\s*[到至~–—-]))",
            _large_amount, text,
        )
    currencies = "|".join(map(re.escape, _CURRENCIES))
    text = re.sub(
        rf"(?<![A-Za-z])({currencies})\s*({_SIGNED})([万亿]?)\s*[-–—~至到]\s*({_SIGNED})([万亿]?)",
        lambda m: f"{_number(m[2])}{m[3] or m[5]}{_CURRENCIES[m[1]]}到{_number(m[4])}{m[5]}{_CURRENCIES[m[1]]}",
        text,
    )
    text = re.sub(rf"(?<![A-Za-z])({currencies})\s*({_SIGNED})\s*([万亿]?)",
                  lambda m: _number(m[2]) + m[3] + _CURRENCIES[m[1]], text)
    text = re.sub(rf"({_SIGNED})\s*([万亿]?)\s*({currencies})(?![A-Za-z])",
                  lambda m: _number(m[1]) + m[2] + _CURRENCIES[m[3]], text)
    units = "|".join(map(re.escape, _UNITS))
    text = re.sub(rf"({_SIGNED})\s*({units})(?![A-Za-z0-9])",
                  lambda m: (m[1] if number_mode == "native" else _number(m[1])) + _UNITS[m[2]], text)
    text = re.sub(r"(?<![A-Za-z])CVE-([0-9]{4})-([0-9]+)(?![0-9])",
                  lambda m: "C V E " + m[1].translate(_DIGIT_MAP) + "，" + m[2].translate(_DIGIT_MAP), text)
    text = re.sub(rf"({_SIGNED})\s*(元|美元|欧元|人|次)\s*/\s*(小时|分钟|秒|吨|千瓦时|年|月|天)",
                  lambda m: f"每{m[3]}{_number(m[1])}{m[2]}", text)
    text = re.sub(rf"({_SIGNED})\s*((?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元))",
                  lambda m: _number(m[1]) + m[2], text)
    # Keep the components of software versions, identifiers and dates distinct.
    version = r"[0-9]+(?:\.[0-9]+){2,}"

    def read_version(value):
        return "点".join(part.translate(_DIGIT_MAP) for part in value.split("."))

    text = re.sub(rf"(?<![A-Za-z0-9])v?({version})(?:\s*[-–—~]\s*v?({version}))?",
                  lambda m: read_version(m[1]) + ("到" + read_version(m[2]) if m[2] else ""),
                  text, flags=re.I)
    text = re.sub(r"(?<=[A-Za-z])-(?=[0-9])", " ", text)
    text = re.sub(rf"({_SIGNED})\s*[-–—~]\s*({_SIGNED})",
                  lambda m: _number(m[1]) + "到" + _number(m[2]), text)
    text = re.sub(rf"({_NUMBER})\s*([×÷:])\s*({_NUMBER})",
                  lambda m: _number(m[1]) + {"×": "乘以", "÷": "除以", ":": "比"}[m[2]] + _number(m[3]), text)
    text = re.sub(r"(?<![\d/])([0-9]+)\s*/\s*([0-9]+)(?![\d/])",
                  lambda m: _number(m[2]) + "分之" + _number(m[1]), text)
    if number_mode == "expand":
        text = re.sub(_SIGNED, lambda m: _number(m[0]), text)
    # Explain connectors where they carry meaning, and remove purely visual markup.
    text = re.sub(r"(?<=[A-Za-z\u3400-\u9fff])\s*[/&]\s*(?=[A-Za-z\u3400-\u9fff])", "和", text)
    text = re.sub(r"[《》〈〉「」『』“”\"]", "", text)
    text = re.sub(r"[()[\]{}【】]", "，", text)
    text = text.replace(";", "；")
    text = re.sub(r"[：:、]|[–—]{1,}|\.{2,}", "，", text)
    text = re.sub(r"(?<![A-Za-z])[A-Z]{2,5}(?![A-Za-z])", lambda m: m[0] if "A" in m[0] else " ".join(m[0]), text)
    text = re.sub(r"[,，]+(?=[。！？.!?])|(?<=[。！？.!?])[,，]+", "", text)
    text = re.sub(r"[,，]+", "，", text)
    text = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", text)
    return _decimal_phrasing(normalize_repeated_units(text.strip(" ,，")))


# A request containing only one of these units can be timed without guessing
# word positions from character counts. Do not isolate ordinary short numbers.
_CONTIGUOUS = re.compile(
    rf"(?:{_DECIMAL}|[0-9]+\.[0-9]+){_MEASURE}"
    rf"|[正负]?(?:[百千万]分之)[{_DIGITS}十百千万亿]+点[{_DIGITS}]+"
    rf"|(?:[\u3400-\u9fff]{{2,3}}地铁|地铁|轨道交通)?[{_DIGITS}十百0-9]+号线"
    r"|全国社会保障基金(?:境内投资管理办法)?"
    r"|(?:[A-Z] ){2,4}[A-Z] [一二三四五六七八九十零]+(?:点[一二三四五六七八九零]+)*"
)


def contiguous(text):
    return bool(_CONTIGUOUS.fullmatch(text.rstrip("。，！？；")))


_SPOKEN_GROUP = re.compile(
    _CONTIGUOUS.pattern + "|" + PROTECTED_NAME + "|" +
    rf"[正负]?(?:[百千万]分之)?[零〇一二两三四五六七八九十百千万亿点\d]+(?:\.\d+)*(?:{_MEASURE}|财年|年|月|日|人民币|票|家|人)?"
    r"|人工智能|半导体制造设备|[A-Za-z]+(?: +[A-Za-z]+)*"
)


class SpeechPhrase(NamedTuple):
    text: str
    boundary: str


def _linked_spans(text, hints):
    return [(m.start(), m.end()) for phrase in hints if phrase
            for m in re.finditer(re.escape(phrase), text)]


def speech_phrases(text: str, maximum: int = 340, hints=()) -> list[SpeechPhrase]:
    """Group complete sentences and split an oversized sentence at a clause."""
    text = text.strip()
    chunks = []
    while len(text) > maximum:
        # Inspect the following character even when a decimal point lands on the limit.
        sentence = [m.end() for m in _STOP.finditer(text, 0, maximum + 1) if m.end() <= maximum]
        clauses = [m.end() for m in _CLAUSE.finditer(text, 0, maximum)]
        boundary = "sentence"
        if sentence and sentence[-1] >= maximum // 3:
            cut = sentence[-1]
        elif clauses and clauses[-1] >= maximum // 3:
            boundary = "clause"
            cut = clauses[-1]
            # Keep both ends of a comparison in one request when the preceding
            # clause already provides a usable break.
            if (len(clauses) > 1 and clauses[-2] >= maximum // 3
                    and re.search(rf"(?:从|由)(?:原来的)?{_DECIMAL}{_MEASURE}?，$|相比，$", text[:cut])
                    and len(text) - clauses[-2] <= maximum):
                cut = clauses[-2]
        else:
            boundary = "forced"
            words = [m.end() for m in re.finditer(r"\s+", text[:maximum])]
            cut = words[-1] if words and words[-1] >= maximum // 2 else maximum
            spans = _linked_spans(text, hints)
            spans.extend(m.span() for m in _SPOKEN_GROUP.finditer(text))
            merged = []
            for start, end in sorted(spans):
                if merged and start < merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                else:
                    merged.append((start, end))
            for start, end in merged:
                if start < cut < end:
                    cut = start or end
                    break
        chunk, text = text[:cut].strip(), text[cut:].lstrip()
        if chunk.endswith("；"):
            boundary = "semicolon"
        chunks.append(SpeechPhrase(chunk, boundary))
    if text:
        chunks.append(SpeechPhrase(text if text[-1] in _FINAL else text + "。", "sentence"))
    return chunks


def _boundary(text):
    if text[-1] in "。！？":
        return "sentence"
    if text[-1] == "；":
        return "semicolon"
    return "clause" if text[-1] in _FINAL else "forced"


def broadcast_phrases(text, maximum, hints=()):
    """Anchor a few high-risk units to their own WAV. Never strand punctuation or a short suffix."""
    result = []
    for phrase in speech_phrases(text, maximum, hints):
        start = 0
        linked = _linked_spans(phrase.text, hints)
        for match in _CONTIGUOUS.finditer(phrase.text):
            if any(l < match.start() < r or l < match.end() < r for l, r in linked):
                continue
            before = phrase.text[start:match.start()].rstrip()
            end = match.end()
            while end < len(phrase.text) and phrase.text[end] in _FINAL:
                end += 1
            rest = phrase.text[end:].strip()
            if (before and len(before) < 4) or (rest and len(rest) < 4):
                continue
            # Keep baselines with their predicate, even if their unit is long.
            if before.endswith(("比", "从", "由", "与", "的", "至", "为")) or rest.startswith(("相比", "升至", "降至")):
                continue
            if before:
                result.append(SpeechPhrase(before, _boundary(before)))
            unit = phrase.text[match.start():end]
            result.append(SpeechPhrase(unit, _boundary(unit) if rest else phrase.boundary))
            start = end
        if tail := phrase.text[start:].strip():
            result.append(SpeechPhrase(tail, phrase.boundary))
    return result


def speech_chunks(text: str, maximum: int = 340) -> list[str]:
    return [phrase.text for phrase in speech_phrases(text, maximum)]
