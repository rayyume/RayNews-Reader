"""Prepare a factual Chinese voice script for a plain-text TTS engine."""

from __future__ import annotations

from datetime import date
import re
import unicodedata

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
_ALIASES = {"RayNews": "Ray,News", "Ray News": "Ray,News", "ChatGPT": "Chat G P T", "OpenAI": "Open A I",
            "SpaceX": "Space X", "GPT-Ada": "G P T 艾达", "AI": "人工智能", "GDP": "国内生产总值", "CPI": "居民消费价格指数",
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


def prepare_spoken(text: str, aliases: dict[str, str] | None = None) -> str:
    """Expand written notation while keeping the validated editorial transcript intact."""
    text = re.sub(r"(?m)^\s*(?:[0-9]{1,3}[.)、]|[-•])\s+", "", text)
    text = unicodedata.normalize("NFKC", _plain_line(text))
    text = _lexicon(text, aliases or {})
    text = _DATE.sub(_date, text)
    text = _TIME.sub(_time, text)
    text = re.sub(rf"({_SIGNED})\s*[%‰‱]?\s*[-–—~至到]\s*({_SIGNED})\s*([%‰‱])",
                  lambda m: f"{_ratio(m[1], m[3])}到{_ratio(m[2], m[3])}", text)
    text = re.sub(rf"({_SIGNED})\s*([%‰‱])", lambda m: _ratio(m[1], m[2]), text)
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
                  lambda m: _number(m[1]) + _UNITS[m[2]], text)
    text = re.sub(r"(?<![A-Za-z])CVE-([0-9]{4})-([0-9]+)(?![0-9])",
                  lambda m: "C V E " + m[1].translate(_DIGIT_MAP) + "，" + m[2].translate(_DIGIT_MAP), text)
    text = re.sub(rf"({_SIGNED})\s*(元|美元|欧元|人|次)\s*/\s*(小时|分钟|秒|吨|千瓦时|年|月|天)",
                  lambda m: f"每{m[3]}{_number(m[1])}{m[2]}", text)
    # Keep the components of software versions, identifiers and dates distinct.
    text = re.sub(r"(?<![A-Za-z0-9])v([0-9]+(?:\.[0-9]+)+)", r"\1", text, flags=re.I)
    text = re.sub(r"(?<=[A-Za-z])-(?=[0-9])", " ", text)
    text = re.sub(r"[0-9]+(?:\.[0-9]+){2,}",
                  lambda m: "点".join(part.translate(_DIGIT_MAP) for part in m[0].split(".")), text)
    text = re.sub(rf"({_SIGNED})\s*[-–—~]\s*({_SIGNED})",
                  lambda m: _number(m[1]) + "到" + _number(m[2]), text)
    text = re.sub(rf"({_NUMBER})\s*([×÷:])\s*({_NUMBER})",
                  lambda m: _number(m[1]) + {"×": "乘以", "÷": "除以", ":": "比"}[m[2]] + _number(m[3]), text)
    text = re.sub(r"(?<![\d/])([0-9]+)\s*/\s*([0-9]+)(?![\d/])",
                  lambda m: _number(m[2]) + "分之" + _number(m[1]), text)
    text = re.sub(_SIGNED, lambda m: _number(m[0]), text)
    # Explain connectors where they carry meaning, and remove purely visual markup.
    text = re.sub(r"(?<=[A-Za-z\u3400-\u9fff])\s*[/&]\s*(?=[A-Za-z\u3400-\u9fff])", "和", text)
    text = re.sub(r"[()[\]{}《》〈〉「」『』“”\"【】]", "，", text)
    text = re.sub(r"[：:、;；]|[–—]{1,}|\.{2,}", "，", text)
    text = re.sub(r"(?<![A-Za-z])[A-Z]{2,5}(?![A-Za-z])", lambda m: " ".join(m[0]), text)
    text = re.sub(r"[,，]+(?=[。！？.!?])|(?<=[。！？.!?])[,，]+", "", text)
    text = re.sub(r"[,，]+", "，", text)
    text = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", text)
    return text.strip(" ,，")


def speech_chunks(text: str, maximum: int = 340) -> list[str]:
    """Group complete sentences and split an oversized sentence at a clause."""
    text = text.strip()
    chunks = []
    while len(text) > maximum:
        sentence = [m.end() for m in _STOP.finditer(text, 0, maximum)]
        clauses = [m.end() for m in _CLAUSE.finditer(text, 0, maximum)]
        if sentence and sentence[-1] >= maximum // 3:
            cut = sentence[-1]
        elif clauses and clauses[-1] >= maximum // 3:
            cut = clauses[-1]
        else:
            words = [m.end() for m in re.finditer(r"\s+", text[:maximum])]
            cut = words[-1] if words and words[-1] >= maximum // 2 else maximum
        chunk, text = text[:cut].strip(), text[cut:].lstrip()
        chunks.append(chunk if chunk[-1] in _FINAL else chunk + "，")
    if text:
        chunks.append(text if text[-1] in _FINAL else text + "。")
    return chunks
