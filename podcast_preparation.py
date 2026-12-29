"""Prepare a factual Chinese voice script for a plain-text TTS engine."""

from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

from digest_facts import normalize_repeated_units
from podcast_phrasing import intact_counts, is_classifier, lexical_spans, recurring_terms, starts_nominal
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
    if not {"AI", "智能体"} & aliases.keys():
        entries.setdefault("AI智能体", "智能体")
        entries.setdefault("AI 智能体", entries["AI智能体"])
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
_SPOKEN_UNITS = "|".join(sorted(set(map(re.escape, _UNITS.values())), key=lambda s: (-len(s), s)))
_MEASURE = (rf"(?:个百分点|个基点|(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元)"
            rf"|{_SPOKEN_UNITS}|公顷|级|号线)")
_CHANGE = r"(?:回升|回落|上升|下降|上涨|下跌|增长|减少|提高|降低|提升|下调|上调|增加|下滑|扩大|收窄|升|降)"
_RATE = rf"[正负]?[百千万]分之[{_DIGITS}十百千万亿]+(?:点[{_DIGITS}]+)?"
_CALENDAR_NUMBER = r"[零〇一二两三四五六七八九十0-9]{1,4}"
_YEAR = r"[一二][零〇一二三四五六七八九]{3}年"


def _decimal_phrasing(text: str) -> str:
    # Give Kokoro a phrase boundary after the entire baseline, never inside it.
    change = rf"(?:逐步|进一步)?{_CHANGE}(?:到|至|为)"
    text = re.sub(
        rf"((?:从|由){_YEAR})的?({_RATE})，?({change}{_YEAR})的?(?={_RATE})",
        r"\1的\2，\3的", text,
    )
    text = re.sub(
        rf"((?:从|由){_RATE}到{_RATE})(?={change}{_RATE}到{_RATE})", r"\1，", text,
    )
    baseline = rf"{_DECIMAL}{_MEASURE}?"
    text = re.sub(
        rf"(?<![同环对相占比])(?:比|较)((?:(?:[{_DIGITS}]{{4}}年|去年|上年|前年|上月|上季度)(?:同期)?的)?{baseline})"
        rf"(?=(?:略有|有所|略微|小幅|大幅|明显|进一步)?{_CHANGE})",
        r"与\1相比，", text,
    )
    return re.sub(
        rf"((?:从|由)(?:原来的)?{baseline})(?={change})",
        r"\1，", text,
    )


def _large_amount(m: re.Match) -> str:
    # One decimal place is exactly thousands of the next smaller unit.
    scale = {"万": "", "亿": "万", "万亿": "亿"}[m[3]]
    digit = "两" if m[2] == "2" else m[2].translate(_DIGIT_MAP)
    return _number(m[1]) + m[3][0] + digit + "千" + scale


def _fractional_yi(m: re.Match) -> str:
    """Convert an exact fraction of 亿 into integer 万 without rounding."""
    if m.string[:m.start()].rstrip().endswith(tuple("至到~–—+−-")):
        return m[0]
    value = int(m[1].ljust(4, "0"))
    return ("两" if value == 2 else _number(str(value))) + "万"


def narration_units(text: str) -> str:
    """Clean up slot + unit collisions in podcast copy only."""
    text = normalize_repeated_units(text)
    digit = r"[0-9零〇一二两三四五六七八九十百千万亿]"
    text = re.sub(rf"({digit}人)\s*人(?=送医|送院|住院|就医|入院)", r"\1", text)
    text = re.sub(rf"({digit}倍)\s*倍(?=$|[，。；！？、,.!?]|以上|以下|左右)", r"\1", text)
    text = re.sub(rf"({digit}家)\s*家(?=具备|拥有|获得|入选)", r"\1", text)
    return re.sub(r"((?:19\d{2}|20\d{2}|[一二][零〇一二三四五六七八九]{3})年)\s*年度", r"\1度", text)


_SERIAL = re.compile(
    r"((?:拨打|拨通|致电|请拨|热线|电话(?:号码)?|编号|航班号|邮编|证券代码|股票代码)"
    r"(?:了|为|是)?\s*[:：]?\s*)([0-9]{3,18})(?!,\d)"
    r"(?=\s*(?:$|[，,。；;、？！!?）)」”]|报警|急救|求助|咨询|问询|举报|热线|转接|发布|更新|后))"
)
_STAMP = re.compile(r"(?<![A-Za-z0-9_./])((?:19|20)[0-9]{2})([01][0-9])([0-3][0-9])(?![0-9])")


def _date_stamp(m: re.Match) -> str:
    # Valid calendar digits alone do not distinguish a report date from a count.
    left = m.string[:m.start()].rstrip(" :：")
    right = m.string[m.end():].lstrip()
    if left.endswith(("编号", "代码", "型号", "号码", "订单", "版本")):
        return m[0]
    if not right.startswith(("日报", "早报", "周报", "发布", "更新", "刊发")) and not (
        left.endswith(("日期", "日期为", "日期是", "截至", "出版于", "发布于", "更新于",
                       "研报", "报告", "聚焦", "早报", "周报", "日报"))
        and re.match(r"$|[，,。；：、》」”）)—–]|[0-9]{1,2}:", right)
    ):
        return m[0]
    spoken = _date(m)
    if spoken != m[0] and right.startswith(("日报", "早报", "周报")):
        spoken += "的"
    return spoken


_HOUR = r"(?:[01]?[0-9]|2[0-3])时(?:[0-5]?[0-9]分)?"
_CLOCK_RANGE = re.compile(rf"(?<![\d.])({_HOUR})\s*[-–—~至到]\s*({_HOUR})(?!\d+分)")


def _clock_range(m: re.Match) -> str:
    def hour(value):
        h, minutes = value.rstrip("分").split("时")
        name = "两" if int(h) == 2 else _number(str(int(h)))
        return name + "点" + (_number(minutes) + "分" if minutes and int(minutes) else "")

    return hour(m[1]) + "到" + hour(m[2])


def _context_numbers(text: str) -> str:
    """Resolve roles before the generic amount, clock and cardinal passes."""
    text = _SERIAL.sub(lambda m: m[1] + m[2].translate(_DIGIT_MAP), text)
    text = re.sub(r"(?<![A-Za-z0-9.])(?:911|110|119|120)(?=报警电话|急救电话|火警电话)",
                  lambda m: m[0].translate(_DIGIT_MAP), text)
    text = _STAMP.sub(_date_stamp, text)
    text = re.sub(r"((?:比分|比例|比率)(?:为|是)?\s*)([0-9]+):([0-9]+)(?![:0-9])",
                  lambda m: m[1] + _number(m[2]) + "比" + _number(m[3]), text)
    text = _CLOCK_RANGE.sub(_clock_range, text)
    text = re.sub(rf"({_TIME.pattern})\s*[-–—~至到]\s*(?={_TIME.pattern})", r"\1到", text)
    return _TIME.sub(lambda m: re.sub("^二点", "两点", _time(m)), text)


_COUNTERS = r"(?:万亿|[百千万亿])?(?:名|人(?!民币)|家|小时|个月|位|件|份|股|款|辆|场|架|艘|户|座|个|次(?!元|方))"
_COUNT_UNIT = rf"(?:{_COUNTERS}|{_MEASURE}|所|趟|项|张|吨|票|倍|天|分钟|秒)"
# An indefinite count is a single phrase too. Never replace it with a
# specific number, or attach the end of a noun such as 人数 to the next word.
_APPROX_COUNT = (rf"(?:(?<![人总少多指参系分函次])数|几)[十百千万亿]{{0,2}}"
                 rf"(?:个小时|个星期|{_COUNT_UNIT}|周|日|年)")
_UNITS_ONE = re.compile(r"(?:(?<=十)|(?<=[百千万亿]零))一(?![百千万亿])(?=[\u3400-\u9fff])")


def _cardinal(m: re.Match) -> str:
    if (m[0] == "2" and not re.search(r"第\s*$|[a-zA-Z]$", m.string[:m.start()])
            and re.match(_COUNTERS, m.string[m.end():].lstrip())):
        return "两"
    return _number(m[0])


def prepare_spoken(text: str, aliases: dict[str, str] | None = None, *, number_mode="expand") -> str:
    """Expand written notation while keeping the validated editorial transcript intact."""
    text = re.sub(r"(?m)^\s*(?:[0-9]{1,3}[.)、]|[-•])\s+", "", text)
    text = unicodedata.normalize("NFKC", _plain_line(text))
    if "API" not in (aliases or {}):
        text = re.sub(r"(?<![A-Za-z])API\s*(?=价格|定价|费用|费率)", "接口调用", text)
    if "token" not in (aliases or {}) and re.search(r"模型|接口调用|推理|大语言|OpenAI|GPT", text):
        text = re.sub(r"每\s*(?:一)?百万\s*tokens?(?![A-Za-z])", "每一百万个词元", text, flags=re.I)
    text = _lexicon(text, aliases or {})
    text = narration_units(text)
    text = re.sub(r"(歼|轰|运|直|歼轰)[-‐‑](?=\d)", r"\1", text)
    text = _DATE.sub(_date, text)
    text = re.sub(r"(?<![\d.])((?:19|20)\d{2})(?=\s*(?:财)?年)", lambda m: m[1].translate(_DIGIT_MAP), text)
    text = re.sub(r"(?<![\d.])((?:19|20)\d{2})(?:\s*[-–—~至到]\s*((?:19|20)\d{2}))?(?=\s*款)",
                  lambda m: m[1].translate(_DIGIT_MAP) + ("到" + m[2].translate(_DIGIT_MAP) if m[2] else ""), text)
    if "发卡" not in (aliases or {}):
        text = re.sub(r"发卡(?=与受理|和受理)", "发行卡片", text)
        text = re.sub(r"发卡(?=机构|银行|业务)", "卡片发行", text)
    text = _context_numbers(text)
    text = re.sub(rf"({_SIGNED})\s*[%‰‱]?\s*[-–—~至到]\s*({_SIGNED})\s*([%‰‱])",
                  lambda m: f"{_ratio(m[1], m[3])}到{_ratio(m[2], m[3])}", text)
    text = re.sub(rf"({_SIGNED})\s*([%‰‱])", lambda m: _ratio(m[1], m[2]), text)
    if number_mode == "expand":
        # Several fractional digits directly before 亿 can sound like a
        # longer digit sequence ending in 一. Keep the original precision
        # of explicit trailing zeroes, ranges, signed amounts and long decimals.
        text = re.sub(
            r"(?<!\d,)(?<![\d.])0\.([0-9]{1,3}[1-9])\s*亿"
            r"(?=(?:美元|港元|日元|欧元|英镑|元|名|人|份|股|件|次)(?!\s*[到至~–—-]))",
            _fractional_yi, text,
        )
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
        text = re.sub(_SIGNED, _cardinal, text)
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
    return _decimal_phrasing(narration_units(text.strip(" ,，")))


def kokoro_zh_input(text: str) -> str:
    """Plain text for the podcast provider, after chunking and before caching."""
    # Some endpoints split at the last comma, leaving a three-syllable clip.
    text = re.sub(r"(今天是[零一二三四五六七八九十0-9年月]+日)，(?=星期[一二三四五六日]。)", r"\1", text)
    # A soft break can move a hesitation out of the year or the last syllable
    # of 人工智能. Avoid blanket spacing before suffixes and unrelated compounds.
    text = re.sub(rf"({_YEAR})(?=[前第]?[一二三四]季度|{_CALENDAR_NUMBER}月{_CALENDAR_NUMBER}日(?!星期))",
                  r"\1 ", text)
    text = re.sub(rf"(?<=[\u3400-\u9fff])({_YEAR})(?=[\u3400-\u9fff]{{2}})"
                  r"(?![零〇一二三四五六七八九十年度初底中末内间前后报会薪的到至起份龄]|以来|之前|之后)", r"\1 ", text)
    text = re.sub(rf"({_YEAR}的)(?={_RATE})", r"\1 ", text)
    text = re.sub(rf"(百分之[{_DIGITS}十百千万亿]+点[{_DIGITS}]+)(?=的)", r"\1 ", text)
    # Repeatedly observed with this term inside a longer noun group. Adding
    # breaks to *all* four-character nouns made other phrases less fluent.
    text = re.sub(r"(?<=[\u3400-\u9fff]{2})人工智能(?=[\u3400-\u9fff]{2})",
                  lambda m: m[0] + (" " if starts_nominal(m.string[m.end():]) else ""), text)
    text = re.sub(r"人工智能(?=项目|游戏|作弊|与|和)", "人工智能 ", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])人工智能(?= )", " 人工智能", text)
    # Misaki may parse 三十一名 as 三十 / 一名, giving the final digit
    # the same tone as 亿. Use the equivalent numeral only in the units
    # place of a compound count or at the end of a decimal measure. Keep
    # 一名, 十一万 and scaled prices like 三点二一亿美元 intact.
    if _UNITS_ONE.search(text):
        intact = intact_counts(text)

        def units_one(match):
            # Keep a complete numeral intact. Forcing an additional boundary
            # can make a correctly pronounced final digit sound detached.
            if match.end() in intact:
                return "一"
            following = match.string[match.end():]
            return "壹" if re.match(_COUNT_UNIT, following) or is_classifier(following[0]) else "一"

        text = _UNITS_ONE.sub(units_one, text)
    text = re.sub(rf"([{_DIGITS}十百千万亿]点[{_DIGITS}]*)一(?![万亿])(?={_MEASURE}|倍)", r"\1壹", text)
    return text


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
    return bool(_CONTIGUOUS.fullmatch(text.replace("壹", "一").rstrip("。，！？；")))


_MONTH_DAY = rf"{_CALENDAR_NUMBER}月{_CALENDAR_NUMBER}[日号](?:星期[一二三四五六日天])?"
_CLOCK = rf"{_CALENDAR_NUMBER}[点时](?:{_CALENDAR_NUMBER}分)?(?:{_CALENDAR_NUMBER}秒)?"
_SPOKEN_GROUP = re.compile(
    rf"{_RATE}[至到]{_RATE}|{_CONTIGUOUS.pattern}|{PROTECTED_NAME}"
    rf"|(?:{_CALENDAR_NUMBER}年 ?)?{_MONTH_DAY}|{_CLOCK}到{_CLOCK}|星期[一二三四五六日天]"
    rf"|{_CALENDAR_NUMBER}[点时]{_CALENDAR_NUMBER}分(?:{_CALENDAR_NUMBER}秒)?"
    rf"|{_CALENDAR_NUMBER}年 ?(?:度|[第前]?[一二三四1-4]季度|{_CALENDAR_NUMBER}月)"
    rf"|{_APPROX_COUNT}"
    rf"|[正负]?(?:[百千万]分之)?[零〇一二两三四五六七八九十百千万亿点\d]+(?:\.\d+)*"
    rf"(?:{_COUNT_UNIT}|财年|年|月|日|人民币|时)?"
    r"|人工智能|智能体|半导体制造设备|盈亏比|[A-Za-z]+(?: +[A-Za-z]+)*"
)


class SpeechPhrase(NamedTuple):
    text: str
    boundary: str


def _linked_spans(text, hints):
    if not hints:
        return []
    # Provider-only spaces may occur inside a longer editorial hint.
    positions = [i for i, char in enumerate(text) if char != " "]
    compact = text.replace(" ", "")
    return [(positions[m.start()], positions[m.end()-1]+1) for phrase in hints
            if (key := phrase.replace(" ", ""))
            for m in re.finditer(re.escape(key), compact)]


def story_phrasing(text, spoken, hints, lexicon, number_mode):
    """A hint can only mark existing speech. It cannot add words to the script."""
    phrases = []
    quoted = re.findall(r'[《「『“"]([\u3400-\u9fffA-Za-z0-9]{2,16})[》」』”"]', text)
    for key in dict.fromkeys([*hints, *lexicon, *quoted]):
        if key not in text:
            continue
        rendered = prepare_spoken(key, lexicon, number_mode=number_mode)
        if (2 <= len(rendered) <= 24 and rendered in spoken
                and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 ]+", rendered)
                and not any(rendered in p for p in phrases)):
            phrases.append(rendered)
    # The on-air lead and the details sometimes repeat a new compound
    # even when neither the dictionary nor the editor recognizes its name.
    lead, _, body = spoken.partition("。")
    for term in recurring_terms(lead, body):
        if not any(term in p or p in term for p in phrases):
            phrases.append(term)
    return phrases


def protected_spans(text, hints=()):
    """Use identical boundaries for forced splits, recognition and TTS retries."""
    text = text.replace("壹", "一")
    spans = _linked_spans(text, hints)
    for m in _SPOKEN_GROUP.finditer(text):
        if len(m[0]) <= 1:
            continue
        start, end = m.span()
        if (end < len(text) and re.fullmatch(r"[零〇一二两三四五六七八九十百千万亿0-9]+", m[0])
                and is_classifier(text[end])):
            end += 1
        spans.append((start, end))
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return sorted([*merged, *lexical_spans(text, merged)])


def speech_phrases(text: str, maximum: int = 340, hints=()) -> list[SpeechPhrase]:
    """Group complete sentences and split an oversized sentence at a clause."""
    text = text.strip()
    chunks = []
    while len(text) > maximum:
        # Inspect the following character even when a decimal point lands on the limit.
        sentence = [m.end() for m in _STOP.finditer(text, 0, maximum + 1) if m.end() <= maximum]
        clauses = [m.end() for m in _CLAUSE.finditer(text, 0, maximum)]
        boundary = "sentence"
        if sentence and (sentence[-1] >= maximum // 3 or len(text) - sentence[-1] <= maximum):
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
            for start, end in protected_spans(text, hints):
                if start < cut < end:
                    cut = start or end
                    break
            # A trailing mark belongs to this utterance, even at the soft limit.
            while cut < len(text) and text[cut] in "。！？!?，、；：":
                boundary = _boundary(text[cut])
                cut += 1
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
