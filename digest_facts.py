"""Extract and check facts that can be matched to existing article evidence."""

from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
import html
import re
import unicodedata


_DATE = r"(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|(?:20\d{2}年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]|20\d{2}\s*年)"
_DURATION = re.compile(r"(\d+)\s*年\s*(\d+)\s*个?月")
_NUMBER = r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
_UNITS = r"万亿美元|亿美元|万美元|万欧元|亿欧元|万元|亿元|美元|欧元|人民币|元|个月|年|天|小时|分钟|人|家|项|架|吨|公里|倍|个百分点|%|亿|万"
_VALUE = re.compile(rf"{_DATE}|{_DURATION.pattern}|(?:US\$|\$|€)\s*{_NUMBER}(?:\s*[亿万])?|{_NUMBER}\s*(?:{_UNITS})?|[零〇一二两三四五六七八九十百千万亿点]+\s*(?:{_UNITS})")
_STAGES = {
    "planned": r"拟于|拟将|预计|计划|即将|将于|预定|expected to|plans to|scheduled",
    "upper_house": r"参议院.{0,12}(?:通过|批准)|senate (?:passes|passed|approves|approved)",
    "both_houses": r"两院.{0,12}(?:通过|批准)|国会.{0,12}(?:通过|批准)|(?:both chambers|congress) (?:passes|passed|approves|approved)",
    "signed": r"签署为法律|签署法案|签署.{0,16}法案|signed into law|signs (?:the |a )?bill",
    "no_veto": r"(?:不会|不打算|无意|将不|不)否决|(?:will not|won't) veto",
    "vetoed": r"否决.{0,12}法案|veto(?:es|ed) (?:the |a )?bill",
    "overridden": r"推翻.{0,10}否决|overrid(?:es|den|ing) (?:the |a )?veto",
    "ruled": r"法院裁定|法院判处|裁定罢免|sentenced|court rules",
    "implemented": r"正式生效|开始实施|已生效|已实施|takes effect|took effect",
    "launched": r"正式发布|正式推出|已发布|正式上线|officially launches|has launched",
    "suspended": r"仍(?:暂停|停运|中断)|继续(?:暂停|停运)|暂停(?:至|到)|尚未恢复|未能恢复|remains suspended",
    "resumed": r"已(?:经)?恢复|(?<!将)(?<!未)恢复运营|恢复正常|has resumed",
}
_STAGE = re.compile("|".join(f"(?P<{key}>{expr})" for key, expr in _STAGES.items()), re.I)
_SLOT = re.compile(r"\{(f\d+)\}")
_CHINESE_NUMBERS = dict(zip("零一二三四五六七八九", range(10)), 〇=0, 两=2)
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}


def plain(value: object, limit: int = 650) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(value or ""))).split())[:limit]


def has_chinese(text: str | None) -> bool:
    han = len(re.findall(r"[\u3400-\u9fff]", text or ""))
    latin = len(re.findall(r"[A-Za-z]", text or ""))
    return han > 0 and 10 * han >= 3 * (han + latin)


def _number(value: str) -> Decimal:
    value = value.replace(",", "")
    if not re.search("[零〇一二两三四五六七八九十百千万亿点]", value):
        return Decimal(value)
    whole, _, fraction = value.partition("点")
    total = section = digit = 0
    for char in whole:
        if char in _CHINESE_NUMBERS:
            digit = digit * 10 + _CHINESE_NUMBERS[char]
        elif _CHINESE_UNITS[char] < 10000:
            section += (digit or 1) * _CHINESE_UNITS[char]
            digit = 0
        else:
            total = (total + section + digit) * _CHINESE_UNITS[char] if char == "亿" else total + (section + digit) * 10000
            section = digit = 0
    fractional = "".join(str(_CHINESE_NUMBERS[char]) for char in fraction)
    return Decimal(f"{total + section + digit}.{fractional or '0'}")


def _fact(display: str) -> tuple[str, str, str]:
    match = _DURATION.fullmatch(display)
    if match:
        return "number", str(int(match[1]) * 12 + int(match[2])), "月"
    if re.fullmatch(_DATE, display):
        return "date", "-".join(str(int(part)) for part in re.findall(r"\d+", display)), ""
    prefix = re.match(r"US\$|\$|€", display)
    if prefix:
        rest = display[prefix.end():].strip()
        display = rest + ("欧元" if prefix[0] == "€" else "美元")
    match = re.fullmatch(rf"({_NUMBER}|[零〇一二两三四五六七八九十百千万亿点]+?)\s*({_UNITS})?", display)
    if not match:
        return "literal", display.casefold(), ""
    try:
        value, unit = _number(match[1]), match[2] or ""
    except (ArithmeticError, KeyError):
        return "literal", display.casefold(), ""
    if unit.startswith("万亿"):
        value, unit = value * 10 ** 12, unit[2:]
    elif unit.startswith(("亿", "万")):
        value, unit = value * _CHINESE_UNITS[unit[0]], unit[1:]
    if unit == "个月":
        unit = "月"
    return "number", format(value.normalize(), "f"), unit


def atoms(text: str) -> list[tuple[str, str, str, str, str]]:
    """Match explicit values, preserving display text and planned/actual status."""
    normalized = unicodedata.normalize("NFKC", text)
    result = []
    for match in _STAGE.finditer(normalized):
        nearby = re.split(r"[。；;!?，,]", normalized[:match.start()])[-1][-14:]
        planned = (match.lastgroup in {"planned", "no_veto"} or re.search(_STAGES["planned"], nearby, re.I)
                   or (match.lastgroup == "signed" and re.search(r"[拟将要]$|will $", nearby, re.I)))
        result.append(("stage", match.lastgroup, "", match[0], "planned" if planned else "reported"))
    for match in _VALUE.finditer(normalized):
        display = match[0].strip()
        kind, value, unit = _fact(display)
        nearby = re.split(r"[。；;!?]", normalized[:match.start()])[-1][-18:]
        status = "planned" if kind == "date" and re.search(_STAGES["planned"], nearby, re.I) else "reported"
        result.append((kind, value, unit, display, status))
    return result


def article_facts(article: dict) -> list[dict]:
    signal = article.get("digest_signals") or {}
    evidence = "。".join(dict.fromkeys(plain(value) for value in (
        article.get("title"), article.get("original_title"), signal.get("action"), article.get("summary"),
    ) if value))
    facts = {}
    for kind, value, unit, display, status in atoms(evidence):
        facts.setdefault((kind, value, unit, status), {
            "kind": kind, "value": value, "unit": unit, "display": display,
            "article_ids": [article["id"]], "status": status,
        })
    return list(facts.values())[:30]


def compatible(left: dict, right: dict) -> bool:
    """Guard against clear stage and headline-value disagreements."""
    a, b = [atoms(plain(row.get("title") or row.get("event"), 200) + "。"
                  + plain((row.get("digest_signals") or row).get("action"), 60))
            for row in (left, right)]
    stages = [{(item[1], item[4]) for item in items if item[0] == "stage"} for items in (a, b)]
    intentions = {("no_veto", "planned"), ("signed", "planned")}
    for stage in stages:
        if stage & intentions:
            stage.update(intentions)
    if all(stages) and stages[0].isdisjoint(stages[1]):
        return False
    # Short headlines can carry a product version or a single decisive amount.
    for kind, unit in {(item[0], item[2]) for item in a if item[0] in {"number", "date"}}:
        av, bv = [Counter(item[1] for item in items if item[0] == kind and item[2] == unit) for items in (a, b)]
        if len(av - bv) == len(bv - av) == 1:
            return False
    return True


def collect_facts(articles: list[dict]) -> tuple[list[dict], list[dict]]:
    unique = {}
    fields = defaultdict(lambda: defaultdict(set))
    for article in articles:
        for fact in article_facts(article):
            key = tuple(fact[field] for field in ("kind", "value", "unit", "status"))
            if key in unique:
                unique[key]["article_ids"].append(article["id"])
            else:
                unique[key] = fact
            if fact["kind"] in {"stage", "date", "number"}:
                field = fact["kind"], fact["unit"], fact["status"]
                fields[field][article["id"]].add(fact["value"])
    conflicts = []
    for field, by_article in fields.items():
        if field[0] == "number" and not field[1]:
            continue  # Bare numbers frequently represent unrelated versions and identifiers.
        single = {next(iter(values)) for values in by_article.values() if len(values) == 1}
        opposing_service_outcome = field == ("stage", "", "reported") and any(
            {"suspended", "resumed"} <= values for values in by_article.values()
        )
        if opposing_service_outcome:
            single.update({"suspended", "resumed"})
        if len(single) > 1:
            conflicts.append({"kind": field[0], "unit": field[1], "status": field[2],
                              "values": sorted(single)})
    for index, fact in enumerate(unique.values(), 1):
        fact["key"] = f"f{index}"
        fact["disputed"] = any(
            fact["kind"] == conflict["kind"] and fact["unit"] == conflict["unit"]
            and fact["status"] == conflict["status"] and fact["value"] in conflict["values"]
            for conflict in conflicts
        )
    return list(unique.values()), conflicts


def normalize_repeated_units(text: str) -> str:
    """Repair duplicated units without changing words such as 年年 or 人人."""
    # Only collapse a unit where the following words disambiguate it from
    # a new noun (年度、天气、项目) or a genuine reduplication (年年增长).
    digit = r"[0-9零〇一二两三四五六七八九十百千万亿]"
    text = re.sub(rf"({digit}年)\s*年(?=每年|保持|前[一二三四1234]季度|$|[，。！？；、,.!?])", r"\1", text)
    text = re.sub(rf"({digit}天)\s*天(?=$|[，。！？；、,.!?])", r"\1", text)
    text = re.sub(rf"({digit}项)\s*项(?=补偿|措施|政策|计划|规定|改革|任务|建议)", r"\1", text)
    text = re.sub(r"((?:19\d{2}|20\d{2}|[一二][零〇一二三四五六七八九]{3})年)\s*年(?!度|底|初|末|中|内|前|后|会|报|份|龄|薪)", r"\1", text)
    return re.sub(r"([0-9零〇一二两三四五六七八九十百千万亿]人)\s*人(?=失踪|死亡|遇难|受伤|获救|被困|被捕)", r"\1", text)


def render_fact_text(template: str, facts: list[dict], *, require_slots: bool = False,
                     source_evidence: str = "") -> str | None:
    if not isinstance(template, str) or not template.strip():
        return None
    allowed = {fact["key"]: fact for fact in facts if not fact.get("disputed")}
    matches = list(_SLOT.finditer(template))
    bare = _SLOT.sub("", template)
    if re.search(r"[{}\[\]]", bare) or any(match[1] not in allowed for match in matches):
        return None
    values = {(f["kind"], f["value"], f["unit"], f["status"]) for f in allowed.values()}
    all_values = {(f["kind"], f["value"], f["unit"], f["status"]) for f in facts}
    evidenced = {(kind, value, unit, status) for kind, value, unit, _, status in atoms(source_evidence)}
    for kind, value, unit, _, status in atoms(bare):
        fact = kind, value, unit, status
        if fact in values and (not require_slots or (kind == "number" and not unit)):
            continue
        if (fact in all_values or fact not in evidenced or kind != "number"
                or unit not in {"人", "家", "项", "架", "吨", "公里"}):
            return None
    rendered = _SLOT.sub(lambda match: allowed[match[1]]["display"], template).strip()
    return normalize_repeated_units(rendered)
