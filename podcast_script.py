"""Select and write a Chinese morning show from a finalized digest."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
import json
import re

from ai_service import AIService
from digest_facts import has_chinese, normalize_repeated_units, plain, render_fact_text
from podcast_preparation import prepare_spoken


MIN_SECONDS, TARGET_SECONDS, MAX_SECONDS = 900, 1050, 1200
DESCRIPTION_ITEM_LIMIT = 10
_CALIBRATION = (
    "这里是 RayNews 全球每日新闻总结。今天，我们一起关注全球各地的新闻。稍后，我们将回顾"
    "有关公共政策、技术和商业的最新消息，并说明几项重要决定对听众的影响。"
)
WEEKDAYS = "一二三四五六日"
BRAND_LINE = "RayNews. Redefine the news."
BRAND_SPOKEN = "Ray News. Redefine the news."
INTRO_TRANSITION = "接下来一起回顾过去二十四小时全球新闻资讯，听听过去一天发生了什么。"
OUTRO = "以上就是今天的全球新闻总结。感谢收听。我们明天见。"
_NARRATION_META = re.compile(
    r"(?:^|(?<=[。！？；，、：\s]))(?:"
    r"(?:根据|按照|据)(?:这份|本期|今天的|昨天的|上一期)?(?:每日)?(?:日报|新闻总结)"
    r"|(?:这份|本期|昨天的|上一期)?日报(?:称|表示|指出|提到|说(?:的是)?|显示|给出|写道|援引|转引|报道)"
    r"|(?:这条|这则)(?:新闻|报道|消息)(?:说的是|讲的是|的重点是))"
)


def speech_units(text):
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    english = sum(max(1.5, len(word) * .42) for word in re.findall(r"[a-zA-Z]+", text))
    digits = len(re.findall(r"\d", text)) * 1.2
    stops = len(re.findall(r"[，。？！、；：,.?!;:]", text)) * .9
    return cjk + english + digits + stops


def queues(snapshot, config=None):
    categories = snapshot.get("categories", {})
    mapping = config["category_map"] if config is not None else {}
    section_order = config["section_order"] if config is not None else categories
    result = defaultdict(list)
    seen = set()
    for event in snapshot["events"]:
        if event["event_id"] in seen:
            continue
        seen.add(event["event_id"])
        category = event.get("primary_category") or "Uncategorized"
        section = mapping.get(category, category)
        result[section].append(event)
    for items in result.values():
        items.sort(key=lambda event: (-event["score"], event["position"]))
    order = [key for key in section_order if key in result]
    order.extend(key for key in result if key not in order)
    return {key: {"label": categories.get(key, "待分类" if key == "Uncategorized" else key),
                  "events": result[key]} for key in order}


def selection(ordered, config, rate):
    """Fill the show from ranked queues with redistribution of empty quotas."""
    estimated = {}
    number_mode = config.get("number_mode", "expand")
    for key, section in ordered.items():
        for event in section["events"]:
            body = event.get("summary") or event["headline"]
            size = (speech_units(prepare_spoken(body, config["lexicon"], number_mode=number_mode))
                    + speech_units(prepare_spoken(event["headline"], config["lexicon"], number_mode=number_mode)) * .45)
            importance = max(0, event["score"] - 45) * 4
            seconds = max(24, min(88, (size * 1.3 + importance + 45) / rate))
            estimated[event["event_id"]] = round(seconds, 1)
    count = {key: 0 for key in ordered}
    allocated = {key: 0.0 for key in ordered}
    available = TARGET_SECONDS - 55 - 9 * len(ordered)
    while True:
        eligible = [key for key, section in ordered.items() if count[key] < len(section["events"])]
        if not eligible:
            break
        section = min(eligible, key=lambda key: allocated[key] / config["section_weights"].get(key, 1))
        event = ordered[section]["events"][count[section]]
        seconds = estimated[event["event_id"]]
        if sum(allocated.values()) + seconds > available and any(count.values()):
            break
        count[section] += 1
        allocated[section] += seconds
    return count, estimated


def _source_copy(event):
    for field in ("summary", "headline", "standard_title"):
        text = _NARRATION_META.sub("", plain(event.get(field), 1800)).strip("。，、 ")
        if has_chinese(text):
            return normalize_repeated_units(text) + ("" if text.endswith(("！", "？")) else "。")
    return ""


def _render_script(event, text):
    facts = event.get("facts", [])
    rendered = render_fact_text(text, facts, require_slots=True)
    if has_chinese(rendered):
        return rendered, "strict"
    evidence = "。".join(plain(event.get(field)) for field in ("summary", "headline", "standard_title"))
    rendered = render_fact_text(text, facts, require_slots=True, source_evidence=evidence)
    return (rendered, "lenient") if has_chinese(rendered) else ("", "skipped")


def story_copy(event, script, shortened):
    key = event["event_id"]
    if key not in shortened:
        text, method = _render_script(event, script.get(key, ""))
        if text and not _NARRATION_META.search(text):
            return text, method
    text = _source_copy(event)
    return text, ("shortened" if key in shortened else "source") if text else "skipped"


def title_coverage(headline, text):
    parts = re.findall(r"[\u3400-\u9fff]+|[A-Za-z0-9]+", headline)
    tokens = {word.lower() for word in parts if word.isascii() and len(word) > 1}
    tokens.update(word[i:i + 2] for word in parts if not word.isascii() for i in range(len(word) - 1))
    first = re.split(r"[。！？!?]|\.(?=\s|$)", text, maxsplit=1)[0].lower()
    return round(sum(token in first for token in tokens) / len(tokens), 2) if tokens else None


def _candidate(event, seconds, rate, section):
    return {"event_id": event["event_id"], "section": section, "headline": event["headline"],
            "summary": event["summary"], "seconds": seconds, "target_units": round(seconds * rate),
            "publishers": [source["media"] for source in event.get("sources", [])][:5],
            "facts": {f["key"]: f["display"] for f in event.get("facts", []) if not f.get("disputed")}}


def digest_headlines_by_section(snapshot):
    sections = {}
    for key, section in queues(snapshot).items():
        headlines = {event["event_id"]: event["headline"] for event in section["events"] if event.get("headline")}
        if headlines:
            sections[key] = {"label": section["label"], "headlines": headlines}
    return sections


def request_script(service, ordered, count, estimated, rate, digest_sections):
    payload = [
        _candidate(event, estimated[event["event_id"]], rate, key)
        for key, section in ordered.items()
        for event in section["events"][:count[key] + 2]
    ]
    raw = service.chat([
        {"role": "system", "content": (
            "你是 RayNews 新闻播客的编导。交付主持人拿到就能播出的普通话成品台本，以及给听众看的单集简介。"
            "口播正文 items 只使用 script_items 中的材料。"
            "用普通话为只听一遍的听众写稿。首句把 headline 的主体、动作和对象说清楚，标题融入首句。"
            "接着从 summary 和 facts 选一到两句新信息，优先交代影响、时间或下一步。信息少时一句即可。"
            "全期同一背景只交代一次，各条先说自己的新增进展。"
            "未经证实的指控必须有明确出处。来源材料没有支撑的个人指控省略。"
            "不要逐字念完标题再复述摘要。主体切换时补出名称，避免指代不清。"
            "把多层定语拆成短句。每句尽量不超过40字，数字密集时分句，不拆开数值和单位。"
            "比较中若基准值是小数，优先写成‘与上年的基准值相比，略有回升’或‘从原值，提升到目标值’的句式。"
            "用原有事实占位符替代示例中的数值，只在材料明确时描述变化方向和幅度，保留预测语气。"
            "保留 OpenAI、SpaceX 等品牌的原拼写，英文缩写不要逐字加空格。通用职衔如 CEO 读作首席执行官。"
            "模型计费语境下可将 API 价格写为接口调用价格，token 写为词元。保留计价单位和占位符，其他含义不要套用。"
            "使用自然的逗号和句号，不写括号、引号、书名号、项目符号、停顿指令或语音标记。"
            "每条集中在一个事件，按栏目和输入顺序。遇到估计、指控、公司公布的基准等，"
            "点出具体机构或当事人，例如‘瑞银估计’或‘监管机构指控’，保留预期、待签署等状态。"
            "禁用‘根据日报’、‘日报称’、‘这条消息说的是’等转述稿件的句式。"
            "不要点评编辑过程或用泛泛结论凑长度。直接说清事实和为什么值得听。"
            "日期、数量、金额和阶段沿用给定占位符，如 {f1}，未给出的值省略。占位符已带的单位不要重复写。"
            "每句一个重点，在完整短语后换气。交付各条正文，片头、转场、片尾和停顿由节目模板负责。"
            "单集简介 description 只参考 daily_digest_sections 里按栏目归类的日报标题。"
            "各栏目的 headlines 已按日报重要性从高到低排列。description 用事件编号作键，为每条标题各写一则中文短语。"
            f"每则短语最多{DESCRIPTION_ITEM_LIMIT}个字符，汉字、数字、字母和空格都计入。可以用通行简称和省略次要细节。"
            "尽量保留核心主体和进展，区分指控、预期和已发生的事件。只使用标题支持的事实。"
            "每个事件编号都要有一则短语，包括未选入口播的新闻。省略链接、占位符和句末标点。"
            '返回 JSON {"description":{"article-1":"国会通过芯片管制"},'
            '"items":[{"event_id":"article-1","section":"News","text":"..."}]}。'
        )},
        {"role": "user", "content": json.dumps({"script_items": payload, "daily_digest_sections": digest_sections},
                                              ensure_ascii=False)},
    ], max_tokens=8192)
    data = AIService._digest_json(raw)
    script = validate_script(data.get("items"), payload, ordered)
    description = data.get("description")
    summaries = {}
    if isinstance(description, dict):
        summaries = {event_id: summary
                     for section in digest_sections.values() for event_id in section["headlines"]
                     if (summary := _clean_description_item(description.get(event_id)))}
    return raw.strip()[:40000], script, summaries


def validate_script(items, payload, ordered):
    if not isinstance(items, list):
        raise ValueError("invalid podcast script structure")
    positions = {row["event_id"]: (index, row["section"]) for index, row in enumerate(payload)}
    events = {event["event_id"]: event for section in ordered.values() for event in section["events"]}
    result, previous, conflicts = {}, -1, set()
    for row in items:
        if not isinstance(row, dict) or not isinstance(row.get("event_id"), str):
            continue
        key = row["event_id"]
        if key in result:
            conflicts.add(key)
            continue
        if key not in positions or positions[key][0] <= previous or row.get("section") != positions[key][1]:
            continue
        text = row.get("text")
        if not isinstance(text, str) or not 10 <= len(text) <= 1600 or re.search(r"https?://|【|】", text):
            continue
        rendered, _ = _render_script(events[key], text)
        if rendered and not _NARRATION_META.search(rendered):
            result[key] = text
            previous = positions[key][0]
    return {key: value for key, value in result.items() if key not in conflicts}


def episode_title(publication_day):
    return publication_day.strftime("%y%m%d") + "-RayNews全球每日新闻总结"


def _clean_description_item(value):
    if not isinstance(value, str):
        return ""
    summary = plain(value).rstrip("。；，.!?！？; ")
    if not has_chinese(summary) or len(summary) > DESCRIPTION_ITEM_LIMIT or re.search(r"[。；;！？!?]|https?://|\{f\d+\}|^[-*#]", summary):
        return ""
    return summary


def episode_summary(digest_day, digest_sections, summaries):
    day = date.fromisoformat(digest_day)
    parts = [f"{day.year}年{day.month}月{day.day}日每日总结。"]
    for section in digest_sections.values():
        snippets = [summaries.get(event_id) or _clean_description_item(headline)
                    for event_id, headline in section["headlines"].items()]
        included = [snippet for snippet in snippets if snippet]
        if len(included) < len(snippets):
            included.append("其余见当日日报")
        parts.append(f"【{section['label']}】\n" + "；".join(included) + "。")
    return "\n\n".join(parts)


def opening_lines(publication_day):
    return (
        f"听众朋友们，大家好。今天是{publication_day.year}年"
        f"{publication_day.month}月{publication_day.day}日，星期{WEEKDAYS[publication_day.weekday()]}。"
        + INTRO_TRANSITION
    )


def compose(ordered, count, script, publication_day, lexicon, shortened=None, *, number_mode="expand"):
    shortened = shortened or set()
    segments = [{"key": "brand", "text": BRAND_LINE, "asset": "intro"},
                {"key": "intro", "text": opening_lines(publication_day)}]
    selected = []
    labels = {"first": "首先来看", "middle": "接下来，关注", "last": "最后，来看"}
    stories = {}
    for key, section in ordered.items():
        stories[key] = []
        for event in section["events"][:count[key]]:
            text, method = story_copy(event, script, shortened)
            if text:
                stories[key].append((event, text, method))
    active = [key for key in ordered if stories[key]]
    for index, key in enumerate(active):
        section = ordered[key]
        transition = "first" if index == 0 else "last" if index == len(active) - 1 else "middle"
        heading = "商业新闻" if section["label"] == "商业聚焦" else section["label"]
        segments.append({"key": f"section-{index}", "text": labels[transition] + heading + "。",
                         "chapter": section["label"], "asset": "transition" if index else ""})
        for event, text, method in stories[key]:
            event_id = event["event_id"]
            headline = event.get("headline") or event.get("standard_title") or ""
            coverage = title_coverage(headline, text) if has_chinese(headline) else None
            if (method == "source" and coverage is not None and coverage < .6
                    and len(headline) >= 8 and headline.rstrip("。") not in text):
                text = headline.rstrip("。！？") + "。" + text
                coverage = 1.0
            segments.append({"key": event_id, "text": plain(text, 1800)})
            selected.append({"event_id": event_id, "section": key, "headline": headline,
                             "copy_method": method, "title_coverage": coverage,
                             "sources": event.get("sources", [])})
    segments.append({"key": "outro", "asset": "outro", "text": OUTRO})
    for segment in segments:
        segment["spoken"] = (BRAND_SPOKEN if segment["key"] == "brand"
                             else prepare_spoken(segment["text"], lexicon, number_mode=number_mode))
    return segments, selected
