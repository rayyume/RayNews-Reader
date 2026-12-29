"""Shared Mandarin pronunciations. No article cleanup or editorial rewriting here."""
from __future__ import annotations

import re
from bisect import bisect_left
from datetime import date

from podcast_phrasing import intact_counts, is_classifier, starts_nominal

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


_SPOKEN_UNITS = "|".join(sorted(set(map(re.escape, _UNITS.values())), key=lambda s: (-len(s), s)))
_MEASURE = (rf"(?:个百分点|个基点|(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元)"
            rf"|{_SPOKEN_UNITS}|公顷|级|号线)")
_SPOKEN_RATE = rf"[正负]?[百千万]分之[{_DIGITS}十百千万亿]+(?:点[{_DIGITS}]+)?"
_CALENDAR_NUMBER = r"[零〇一二两三四五六七八九十0-9]{1,4}"
_YEAR = r"[一二][零〇一二三四五六七八九]{3}年"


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


_SERVICE_NUMBERS = {"110": "幺幺零", "119": "幺幺九", "120": "幺二零"}


def _serial_reading(match):
    label, digits = match.groups()
    if digits in _SERVICE_NUMBERS and re.search("拨|致电|热线|电话", label):
        return label + _SERVICE_NUMBERS[digits]
    return label + digits.translate(_DIGIT_MAP)


def _context_numbers(text: str) -> str:
    """Resolve roles before the generic amount, clock and cardinal passes."""
    text = re.sub(r"(?<![A-Za-z0-9.])(?:911|110|119|120)(?=报警电话|急救电话|火警电话)",
                  lambda m: _SERVICE_NUMBERS.get(m[0], m[0].translate(_DIGIT_MAP)), text)
    # Handle a labeled following number first: NFKC turns ， into a potential
    # thousands separator in “拨打119，120急救电话”.
    text = _SERIAL.sub(_serial_reading, text)
    text = _STAMP.sub(_date_stamp, text)
    text = re.sub(r"((?:比分|比例|比率)(?:为|是)?\s*)([0-9]+)[:：]([0-9]+)(?![:：0-9])",
                  lambda m: m[1] + _number(m[2]) + "比" + _number(m[3]), text)
    text = _CLOCK_RANGE.sub(_clock_range, text)
    text = re.sub(rf"({_TIME.pattern})\s*[-–—~至到]\s*(?={_TIME.pattern})", r"\1到", text)
    return _TIME.sub(lambda m: re.sub("^二点", "两点", _time(m)), text)


_COUNTERS = r"(?:万亿|[百千万亿])?(?:名|人(?!民币)|家|小时|个月|位|件|份|股|款|辆|场|架|艘|户|座|个|次(?!元|方))"
_COUNT_UNIT = rf"(?:{_COUNTERS}|{_MEASURE}|所|趟|项|张|吨|票|倍|天|分钟|秒)"
_UNITS_ONE = re.compile(r"(?:(?<=十)|(?<=[百千万亿]零))一(?![百千万亿])(?=[\u3400-\u9fff])")


def _cardinal(m: re.Match, unit=None) -> str:
    value = m[0] if unit is None else m[1]
    if (value == "2" and not re.search(r"第\s*$|[a-zA-Z]$", m.string[:m.start()])
            and re.match(_COUNTERS, unit or m.string[m.end():].lstrip())):
        return "两"
    return _number(value)


def expand_amounts(text):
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
    return text


def kokoro_zh_input(text: str, *, lexical=True) -> str:
    """Plain text for Chinese Kokoro, after chunking and before caching."""
    # Some endpoints split at the last comma, leaving a three-syllable clip.
    text = re.sub(r"(今天是[零一二三四五六七八九十0-9年月]+日)，(?=星期[一二三四五六日]。)", r"\1", text)
    # A soft break can move a hesitation out of the year or the last syllable
    # of 人工智能. Avoid blanket spacing before suffixes and unrelated compounds.
    text = re.sub(rf"({_YEAR})(?=[前第]?[一二三四]季度|{_CALENDAR_NUMBER}月{_CALENDAR_NUMBER}日(?!星期))",
                  r"\1 ", text)
    text = re.sub(rf"(?<=[\u3400-\u9fff])({_YEAR})(?=[\u3400-\u9fff]{{2}})"
                  r"(?![零〇一二三四五六七八九十年度初底中末内间前后报会薪的到至起份龄]|以来|之前|之后)", r"\1 ", text)
    text = re.sub(rf"({_YEAR}的)(?={_SPOKEN_RATE})", r"\1 ", text)
    text = re.sub(rf"(百分之[{_DIGITS}十百千万亿]+点[{_DIGITS}]+)(?=的)", r"\1 ", text)
    # Repeatedly observed with this term inside a longer noun group. Adding
    # breaks to *all* four-character nouns made other phrases less fluent.
    text = re.sub(r"(?<=[\u3400-\u9fff]{2})人工智能(?=[\u3400-\u9fff]{2})",
                  lambda m: m[0] + (" " if lexical and starts_nominal(m.string[m.end():]) else ""), text)
    text = re.sub(r"人工智能(?=项目|游戏|作弊|与|和)", "人工智能 ", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])人工智能(?= )", " 人工智能", text)
    # Misaki may parse 三十一名 as 三十 / 一名, giving the final digit
    # the same tone as 亿. Use the equivalent numeral only in the units
    # place of a compound count or at the end of a decimal measure. Keep
    # 一名, 十一万 and scaled prices like 三点二一亿美元 intact.
    if lexical and _UNITS_ONE.search(text):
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


# Keep written tokens intact even at a forced request boundary. Limit whitespace
# to one line so that paragraph boundaries are always usable.
_UNIT = "|".join(map(re.escape, sorted(_UNITS, key=len, reverse=True)))
_AMOUNT = r"(?:万亿|亿|万)?(?:美元|港元|日元|欧元|英镑|元|人民币)"
_SUFFIX = rf"(?:{_AMOUNT}|{_COUNTERS}|{_UNIT}|[%％‰‱]|个百分点|个基点|公里|千克|摄氏度|公顷|号线|年|月|日|人|吨|亿|万)"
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
    rf"|[正负]?(?:[百千万]分之)?[{_DIGITS}幺〇两十百千万亿点]+(?:{_SUFFIX})?(?:{_CHANGE})?"
    r"|星期[一二三四五六日天]|人工智能|半导体制造设备"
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
    return _cardinal(match, unit) + _UNITS.get(unit, unit)


_WIDTH = str.maketrans("０１２３４５６７８９．％＋－", "0123456789.%+-")


def reading_text(text):
    """Pronounce unambiguous notation only within Chinese reading lines."""
    def line(value):
        if not re.search(r"[\u3400-\u9fff]", value):
            return value
        value = value.translate(_WIDTH)
        value = _DATE.sub(_date, value)
        value = _context_numbers(value)
        value = expand_amounts(value)
        value = _VERSION.sub(lambda m: m[1] + " " + m[2].translate(_DIGIT_MAP).replace(".", "点"), value)
        value = _PREFIX.sub(lambda m: _number(m[2]) + (m[3] or "") + _CURRENCIES[m[1]], value)
        value = _QUANTITY.sub(_quantity, value)
        value = re.sub(r"(?<![0-9:])([0-9]+):([0-9])(?![0-9:])",
                       lambda m: _number(m[1]) + "比" + _number(m[2]), value)
        return _NAME.sub(lambda m: _WEB_NAMES[m[0]], value)

    return "\n".join(line(value) for value in text.split("\n"))
