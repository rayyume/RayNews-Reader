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
# Preserve the identifier in evidence instead of exposing e.g. F-35 as
# a detached negative count. Keep signs on ordinary and monetary values.
_IDENTIFIER = r"(?<![A-Za-z0-9])(?!(?:USD|CNY|EUR|HKD|JPY|GBP)-)[A-Za-z]{1,8}-\d+(?:[.-]\d+)*[A-Za-z]?(?![A-Za-z0-9])"
_VALUE = re.compile(rf"{_DATE}|{_DURATION.pattern}|{_IDENTIFIER}|(?:US\$|\$|€)\s*{_NUMBER}(?:\s*[亿万])?|{_NUMBER}\s*(?:{_UNITS})?|[零〇一二两三四五六七八九十百千万亿点]+\s*(?:{_UNITS})")
_STAGES = {
    "planned": r"拟于|拟将|预计|计划|即将|将于|预定|expected to|plans to|scheduled",
    "upper_house": r"参议院.{0,12}(?:通过|批准)|senate (?:passes|passed|approves|approved)",
    "both_houses": r"两院.{0,12}(?:通过|批准)|国会.{0,12}(?:通过|批准)|(?:both chambers|congress) (?:passes|passed|approves|approved)",
    "declined_signature": r"(?:拒签|(?:拒绝|不会|无意|不打算|不予|不)签署)(?=[^，。；,;]{0,24}法案)",
    "signed": r"(?<!未)(?<!未经)签署(?:为法律|(?=[^，。；,;]{0,16}法案))|signed into law|signs (?:the |a )?bill",
    "no_veto": r"(?:不会|不打算|无意|将不|不)否决|(?:will not|won't) veto",
    "vetoed": r"否决.{0,12}法案|veto(?:es|ed) (?:the |a )?bill",
    "overridden": r"推翻.{0,10}否决|overrid(?:es|den|ing) (?:the |a )?veto",
    "ruled": r"法院裁定|法院判处|裁定罢免|sentenced|court rules",
    "implemented": r"(?:立即|即刻|当天|当日|即日起|正式)生效|开始实施|已生效|已实施|takes effect|took effect",
    "launched": r"正式发布|正式推出|已发布|正式上线|officially launches|has launched",
    "suspended": r"仍(?:暂停|停运|中断)|继续(?:暂停|停运)|暂停(?:至|到)|尚未恢复|未能恢复|remains suspended",
    "resumed": r"已(?:经)?恢复|(?<!将)(?<!未)恢复运营|恢复正常|has resumed",
}
_STAGE = re.compile("|".join(f"(?P<{key}>{expr})" for key, expr in _STAGES.items()), re.I)
# Only for comparing advances. These broad process descriptions are not
# verbatim date/number slots for the writer or podcast narrator.
_PENDING = r"(?:计划|预计|预定|即将|拟将|拟|将|待|尚未|未|准备)"
_PENDING_STAGE = re.compile(rf"^{_PENDING}\s*")
_PROJECT_PROGRESS = (
    r"(?P<approved>获批|获准|获得批准|批准立项|通过审批|\bapproved\b)"
    r"|(?P<building>动工|开工|开建|启动建设|\bconstruction begins\b)"
    r"|(?P<operating>投产|投运|投入使用|投入运营|启动运营|启用|通车|开放交通|开业|开通|上线|\bopens?\b)"
    r"|(?P<halted>临时封闭|关闭|停产|停运|停业|暂停运营|中止运营|\bclosed\b)"
    r"|(?P<resumed>恢复生产|恢复通车|恢复运营|恢复营业|复产|复工|\breopens?\b)"
)
_PROGRESS = re.compile(
    r"(?P<signed>^(?:已经?)?(?:正式)?签署$)|(?P<implemented>^(?:已经?)?(?:正式|开始)?(?:生效|实施)$)"
    r"|(?P<declined_signature>^(?:拒签|拒绝签署|不予签署)$)"
    rf"|{_PROJECT_PROGRESS}", re.I,
)
# In prose, require a status marker attached to the verb. A bare action
# such as 签署 can describe either the plan or its completion.
_FUTURE_TIME = r"(?:明年|后年|明日|明天|下月|下周)(?:[零一二三四五六七八九十\d]{1,3}[月日号]){0,2}"
_MARKED_PROGRESS = re.compile(
    rf"(?:(?P<pending>{_PENDING}(?:于?(?:{_DATE}|{_FUTURE_TIME}))?|{_FUTURE_TIME})|已经?|正式|开始)"
    rf"\s*(?:正式|开始)?(?:(?P<signed>签署)|(?P<implemented>生效|实施)|{_PROJECT_PROGRESS})"
)
_ADJUSTMENT = re.compile(r"(?P<up>上调(?!查|研)|调高|提价|加息)|(?P<down>下调(?!查|研)|调低|降价|降息)")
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
    if re.fullmatch(_IDENTIFIER, display):
        code = display.casefold()
        return "identifier", code, code.partition("-")[0]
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
    def progress(row):
        signal = row.get("digest_signals") or row
        text = plain(row.get("title") or row.get("event"), 200) + "。" + plain(signal.get("action"), 60)
        # A summary can recount many older stages. Use the headline and the
        # signal for the current action only, preferring an explicit stage.
        stage = plain(signal.get("stage"), 35)
        # A compact stage can be the only difference between otherwise
        # identical reports. Keep its status separate from facts in the copy.
        core, pending = _PENDING_STAGE.subn("", stage, count=1)
        phases = {m.lastgroup for m in _PROGRESS.finditer(core)}
        # A missing stage does not establish that the action already happened.
        pending = bool(pending) if phases else None
        if not phases:
            phases = {m.lastgroup for m in _PROGRESS.finditer(text)}
            marked = {
                (m.lastgroup, bool(m["pending"])) for m in _MARKED_PROGRESS.finditer(text)
                # In 投资计划获批 the plan itself is the subject.
                if not (m["pending"] == "计划" and m.lastgroup == "approved")
            }
            # Don't assign one status to a headline with multiple advances
            # or conflicting evidence from its action and title.
            if len(marked) == 1:
                phase, status = marked.pop()
                if not phases or phases == {phase}:
                    phases, pending = {phase}, status
        directions = {m.lastgroup for m in _ADJUSTMENT.finditer(text)}
        return atoms(text), phases, directions, pending

    a, first, left_directions, left_pending = progress(left)
    b, second, right_directions, right_pending = progress(right)
    if left_pending is not None and right_pending is not None and left_pending != right_pending:
        return False
    if left_directions and right_directions and left_directions.isdisjoint(right_directions):
        return False
    if first and second and first.isdisjoint(second):
        return False
    stages = [{(item[1], item[4]) for item in items if item[0] == "stage"} for items in (a, b)]
    signatures = [{key for key, _ in row if key in {"declined_signature", "signed"}} for row in stages]
    if all(signatures) and signatures[0].isdisjoint(signatures[1]):
        return False
    intentions = {("no_veto", "planned"), ("signed", "planned")}
    for stage in stages:
        if stage & intentions:
            stage.update(intentions)
    if all(stages) and stages[0].isdisjoint(stages[1]):
        return False
    # Short headlines can carry a product version or a single decisive amount.
    for kind, unit in {(item[0], item[2]) for item in a if item[0] in {"number", "date", "identifier"}}:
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


def mark_fact_slots(text: str, facts: list[dict]) -> str:
    """Expose whole, unambiguous fact tokens in the writing copy only."""
    if not text or not facts or "{" in text:
        return text
    by_display = defaultdict(list)
    for fact in facts:
        by_display[fact["display"]].append(fact)
    slots = {display: "{" + entries[0]["key"] + "}" for display, entries in by_display.items()
             if len(entries) == 1 and not entries[0].get("disputed")}
    # Match exactly the same complete values as fact extraction. Do not do
    # substring replacement (e.g. '3' in '33%' or '5' inside a date).
    matches = sorted([*_STAGE.finditer(text), *_VALUE.finditer(text)], key=lambda m: m.start())
    pieces = []
    offset = 0
    for match in matches:
        if match.start() < offset or match[0] not in slots:
            continue
        pieces.extend([text[offset:match.start()], slots[match[0]]])
        offset = match.end()
    return "".join(pieces) + text[offset:]


def _claims(text, units):
    for clause in re.split(r"[。！？，；,;!?\n]", text):
        if not (keys := _SLOT.findall(clause)):
            continue
        # A short fragment like "约{f1}" can refer to almost anything.
        if len(re.findall(r"[\u3400-\u9fffA-Za-z]", _SLOT.sub("", clause))) < 3:
            continue

        def marker(match):
            # '1.4万' + '人' and '14001人' must have the same unit context.
            unit = units.get(match[1], "")
            return "{}" if clause.startswith(unit, match.end()) else "{}" + unit

        wording = re.sub(r'[\s《》“”"]', "", _SLOT.sub(marker, clause))
        yield wording, tuple(keys)


def _slots_consistent(template, facts, sources):
    """Reject a changed value in a copied clause, including a bound used as an exact count."""
    units = {f["key"]: f["unit"] for f in facts if f.get("kind") == "number" and f.get("unit")}
    requested = list(_claims(template, units))
    if not requested:
        return True
    known = defaultdict(set)
    for source in dict.fromkeys(s for s in sources if s):
        for wording, slots in _claims(mark_fact_slots(source, facts), units):
            known[wording].add(slots)
    return all(wording not in known or slots in known[wording] for wording, slots in requested)


def render_fact_text(template: str, facts: list[dict], *, require_slots: bool = False,
                     source_evidence: str = "", slot_sources=()) -> str | None:
    if not isinstance(template, str) or not template.strip():
        return None
    allowed = {fact["key"]: fact for fact in facts if not fact.get("disputed")}
    matches = list(_SLOT.finditer(template))
    bare = _SLOT.sub("", template)
    if re.search(r"[{}\[\]]", bare) or any(match[1] not in allowed for match in matches):
        return None
    if matches and slot_sources and not _slots_consistent(template, facts, slot_sources):
        return None
    values = {(f["kind"], f["value"], f["unit"], f["status"]) for f in allowed.values()}
    all_values = {(f["kind"], f["value"], f["unit"], f["status"]) for f in facts}
    evidenced = {(kind, value, unit, status) for kind, value, unit, _, status in atoms(source_evidence)}
    for kind, value, unit, _, status in atoms(bare):
        fact = kind, value, unit, status
        if fact in values and (not require_slots or kind == "identifier" or (kind == "number" and not unit)):
            continue
        if (fact in all_values or fact not in evidenced or kind != "number"
                or unit not in {"人", "家", "项", "架", "吨", "公里"}):
            return None
    rendered = _SLOT.sub(lambda match: allowed[match[1]]["display"], template).strip()
    return normalize_repeated_units(rendered)
