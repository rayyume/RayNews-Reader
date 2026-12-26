"""Prepare a factual Chinese voice script for a plain-text TTS engine."""

from __future__ import annotations

from datetime import date
import re
import unicodedata
from typing import NamedTuple

from digest_facts import normalize_repeated_units
from tts_service import _plain_line


_DIGITS = "零一二三四五六七八九"
_DIGIT_MAP = str.maketrans("0123456789", _DIGITS)
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_SIGNED = rf"[+−-]?{_NUMBER}"
_DATE = re.compile(r"(?<![\d./-])(20[0-9]{2})[-/]([01]?[0-9])[-/]([0-3]?[0-9])(?![\d./-])")
_TIME = re.compile(r"(?<![\d:])([01]?[0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9]))?(?![\d:])")
_RATE = {"%": "百分之", "‰": "千分之", "‱": "万分之"}
_CURRENCIES = {"US$": "美元", "HK$": "港元", "CN¥": "人民币", "USD": "美元", "HKD": "港元",
               "CNY": "人民币", "RMB": "人民币", "JPY": "日元", "€": "欧元", "£": "英镑",
               "¥": "元", "$": "元"}
_UNITS = {"km/h": "公里每小时", "km²": "平方公里", "km2": "平方公里", "km": "公里", "m²": "平方米",
          "m2": "平方米", "m/s": "米每秒", "kg": "千克", "mg": "毫克", "°C": "摄氏度",
          "°F": "华氏度", "kWh": "千瓦时", "MW": "兆瓦", "GW": "吉瓦"}
_ALIASES = {"RayNews": "Ray,News", "Ray News": "Ray,News", "ChatGPT": "Chat G P T", "OpenAI": "OpenAI", "CEO": "首席执行官",
            "SpaceX": "SpaceX", "GPT-Ada": "G P T 艾达", "AI": "人工智能", "GDP": "国内生产总值", "CPI": "居民消费价格指数",
            "R&D": "研发", "Q&A": "问答", "C++": "C Plus Plus", "GB": "G B", "TB": "T B"}
_STOP = re.compile(r"[。！？!?]|\.(?=\s|$)")
_CLAUSE = re.compile(r"[，、；：]")
_FINAL = "。！？!?.,，、；："


def _short_integer(n: int) -> str:
    words = []
    for exponent in range(3, -1, -1):
        digit = n // 10 ** exponent % 10
        if digit:
            words.append(_DIGITS[digit] + ("十百千"[exponent-1] if exponent else ""))
        elif words and n % 10 ** exponent and words[-1] != "零":
            words.append("零")
    return "".join(words)


def _number(value: str, *, digit_sequence: bool = False) -> str:
    number = value.replace(",", "")
    sign = {"-": "负", "−": "负", "+": "正"}.get(number[0], "")
    if sign:
        number = number[1:]
    integer, _, fraction = number.partition(".")
    if digit_sequence or len(integer) > 16 or len(integer) > 1 and integer.startswith("0"):
        spoken = integer.translate(_DIGIT_MAP)
    else:
        n = int(integer)
        spoken = ""
        join_zero = False
        for power, unit in ((12, "万亿"), (8, "亿"), (4, "万"), (0, "")):
            group = n // 10 ** power % 10000
            if group:
                if spoken and (join_zero or group < 1000):
                    spoken += "零"
                spoken += _short_integer(group) + unit
                join_zero = False
            elif spoken:
                join_zero = True
        spoken = spoken.removeprefix("一") if spoken.startswith("一十") else (spoken or "零")
    return sign + spoken + ("点" + fraction.translate(_DIGIT_MAP) if fraction else "")


def _date(match: re.Match) -> str:
    try:
        parsed = date(*(int(value) for value in match.groups()))
    except ValueError:
        return match[0]
    return f"{match[1].translate(_DIGIT_MAP)}年{_number(str(parsed.month))}月{_number(str(parsed.day))}日"


def _time(match: re.Match) -> str:
    hour, minute, second = match.groups()
    words = _number(str(int(hour))) + "点"
    if minute != "00" or second:
        words += _number(minute) + "分"
    if second:
        words += _number(second) + "秒"
    return words


def _ratio(value: str, symbol: str) -> str:
    sign = {"-": "负", "−": "负", "+": "正"}.get(value[0], "")
    return sign + _RATE[symbol] + _number(value[1:] if sign else value)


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
_MEASURE = r"(?:个百分点|个基点|(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元)|公里|千克|吉瓦|摄氏度)"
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
    scale = "万" if m[3] == "亿" else "亿"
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
    text = _TIME.sub(_time, text)
    text = re.sub(rf"({_SIGNED})\s*[%‰‱]?\s*[-–—~至到]\s*({_SIGNED})\s*([%‰‱])",
                  lambda m: f"{_ratio(m[1], m[3])}到{_ratio(m[2], m[3])}", text)
    text = re.sub(rf"({_SIGNED})\s*([%‰‱])", lambda m: _ratio(m[1], m[2]), text)
    if number_mode == "expand":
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
    return _decimal_phrasing(text.strip(" ,，"))


_SPOKEN_GROUP = re.compile(
    rf"[正负]?(?:[百千万]分之)?[零〇一二两三四五六七八九十百千万亿点\d]+(?:\.\d+)*(?:{_MEASURE}|财年|年|月|日|人民币|票|家|人)?"
    r"|人工智能|半导体制造设备|[A-Za-z]+(?: +[A-Za-z]+)*"
)


class SpeechPhrase(NamedTuple):
    text: str
    boundary: str


def speech_phrases(text: str, maximum: int = 340) -> list[SpeechPhrase]:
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
            for group in _SPOKEN_GROUP.finditer(text):
                if group.start() >= cut:
                    break
                if group.end() > cut and group.start() > 0:
                    cut = group.start()
                    break
        chunk, text = text[:cut].strip(), text[cut:].lstrip()
        if chunk.endswith("；"):
            boundary = "semicolon"
        chunks.append(SpeechPhrase(chunk, boundary))
    if text:
        chunks.append(SpeechPhrase(text if text[-1] in _FINAL else text + "。", "sentence"))
    return chunks


def speech_chunks(text: str, maximum: int = 340) -> list[str]:
    return [phrase.text for phrase in speech_phrases(text, maximum)]
