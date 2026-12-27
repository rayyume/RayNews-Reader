"""Shared Mandarin pronunciations. No article cleanup or editorial rewriting here."""
from __future__ import annotations

import re
from bisect import bisect_left
from datetime import date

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


# Keep written tokens intact even at a forced request boundary. Limit whitespace
# to one line so that paragraph boundaries are always usable.
_UNIT = "|".join(map(re.escape, sorted(_UNITS, key=len, reverse=True)))
_AMOUNT = r"(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元|人民币)"
_SUFFIX = rf"(?:{_AMOUNT}|{_UNIT}|[%％‰‱]|个百分点|个基点|公里|千克|摄氏度|公顷|号线|年|月|日|人|吨|亿|万)"
_CHANGE = r"(?:略有|有所|略微|小幅|大幅|明显|进一步)?(?:回升|回落|上升|下降|上涨|下跌|增长|减少)"
# Complete noun phrases used by both reading and broadcast segmentation.
PROTECTED_NAME = (
    r"全国社会保障基金(?:境内投资管理办法)?|(?:国家|全国)?医疗保障局|"
    r"过去[零〇一二两三四五六七八九十百0-9]+(?:个)?(?:小时|月|星期|天|年)|"
    r"(?:地铁|轨道交通)?[一二两三四五六七八九十百0-9]+号线|"
    r"(?:加速|加快|推进)(?:癌症|肿瘤|抗癌)?药物(?:筛选|研发)"
)
_TOKEN = re.compile(
    PROTECTED_NAME + "|" +
    r"[０-９]+(?:[．.][０-９]+)?[％%]?"
    r"|(?:[A-Z] ){1,6}[A-Z](?:-[0-9]+(?:\.[0-9]+)*)?(?![A-Za-z])"
    r"|[vV] [零一二三四五六七八九点]+"
    rf"|(?:US\$|HK\$|CN¥|[$¥€£]|USD|CNY)?[+−-]?[0-9]+(?:[.,:/–~-][0-9]+)*(?:[ \t]*{_SUFFIX})?(?:{_CHANGE})?"
    r"|[A-Za-z][A-Za-z0-9]*(?:[.+&'/_-][A-Za-z0-9]+)*\+{0,2}"
    rf"|[正负]?(?:[百千万]分之)?[{_DIGITS}〇十百千万亿点]+(?:{_SUFFIX})?(?:{_CHANGE})?"
    r"|人工智能|半导体制造设备"
)


def safe_cut(groups, start, cut):
    """Use the near edge unless it would produce an empty request."""
    index = bisect_left(groups, cut, key=lambda match: match.start())
    if index and groups[index - 1].end() > cut:
        match = groups[index - 1]
        return match.start() if match.start() > start else match.end()
    return cut


def protected_tokens(text):
    return list(_TOKEN.finditer(text))


# Preserve ambiguous dates (3/4), bare currency symbols, filenames and IDs.
_WEB_NAMES = {name: _ALIASES[name] for name in ("ChatGPT", "C++", "GB", "TB")}
_WEB_NAMES.update({name: " ".join(name) for name in ("API", "CPU", "GPU", "AI", "GPT", "CEO", "GDP", "CPI")})
_NAME = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, _WEB_NAMES)) + r")(?![A-Za-z0-9_])")
_QUANTITY = re.compile(
    rf"(?<![a-zA-Z0-9_./:+−-])({_SIGNED})[ \t]*({_SUFFIX})(?![a-zA-Z])"
)
_VERSION = re.compile(r"(?<![A-Za-z0-9.])([vV])([0-9]+(?:\.[0-9]+)+)(?![.a-zA-Z0-9_])")
_PREFIX = re.compile(rf"(?<![A-Za-z0-9])(US\$|HK\$|USD|HKD|CNY|RMB|JPY|€|£)[ \t]*({_SIGNED})(万亿|亿|万)?(?![0-9.])")


def _quantity(match):
    value, unit = match.groups()
    if unit in _RATE:
        return _ratio(value, unit)
    if unit == "年" and re.fullmatch(r"(?:19|20)[0-9]{2}", value):
        return value.translate(_DIGIT_MAP) + unit
    return _number(value) + _UNITS.get(unit, unit)


_WIDTH = str.maketrans("０１２３４５６７８９．％＋－", "0123456789.%+-")


def reading_text(text):
    """Pronounce unambiguous notation only within Chinese reading lines."""
    def line(value):
        if not re.search(r"[\u3400-\u9fff]", value):
            return value
        value = value.translate(_WIDTH)
        value = _DATE.sub(_date, value)
        value = re.sub(r"((?:比分|比例|比率)(?:为|是)?\s*)([0-9]+)[:：]([0-9]+)(?![:：0-9])",
                       lambda m: m[1] + _number(m[2]) + "比" + _number(m[3]), value)
        value = _TIME.sub(_time, value)
        value = _VERSION.sub(lambda m: m[1] + " " + m[2].translate(_DIGIT_MAP).replace(".", "点"), value)
        value = _PREFIX.sub(lambda m: _number(m[2]) + (m[3] or "") + _CURRENCIES[m[1]], value)
        value = _QUANTITY.sub(_quantity, value)
        value = re.sub(r"(?<![0-9:])([0-9]+):([0-9])(?![0-9:])",
                       lambda m: _number(m[1]) + "比" + _number(m[2]), value)
        return _NAME.sub(lambda m: _WEB_NAMES[m[0]], value)

    return "\n".join(line(value) for value in text.split("\n"))
