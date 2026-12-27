"""Event-level ranking for the shared daily digest.

Every eligible article enters grouping. AI-derived signals improve event identity
and impact estimates, but a missing signal never removes an article from the run.
"""

from __future__ import annotations

import math
import re
import unicodedata
from urllib.parse import urlsplit
from difflib import SequenceMatcher


from digest_facts import atoms, collect_facts, compatible, has_chinese, render_fact_text
from public_urls import safe_absolute_http_url
from source_categories import local_short_source_name, lookup_source_by_domain


SNAPSHOT_VERSION = 1
SIGNAL_VERSION = 2
MIN_EVENT_SCORE = 55
MAX_DIGEST_EVENTS = 60
SEMANTIC_CANDIDATE_LIMIT = 90


def _plain(value: object, limit: int = 160) -> str:
    text = re.sub(r"<[^>]*>", " ", str(value or ""))
    return " ".join(text.split())[:limit]


def _key(value: object) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", _plain(value).lower())


def _bounded(value: object, maximum: int, default: int = 0) -> int:
    try:
        return max(0, min(maximum, int(value)))
    except (TypeError, ValueError):
        return default


def normalize_signals(article: dict, raw: dict | None) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    entities = raw.get("entities") if isinstance(raw.get("entities"), list) else []
    topics = raw.get("topics") if isinstance(raw.get("topics"), list) else []
    return {
        "event": _plain(raw.get("event") or article.get("title"), 100),
        "entities": [_plain(item, 40) for item in entities[:5] if _plain(item, 40)],
        "action": _plain(raw.get("action"), 55),
        "object": _plain(raw.get("object"), 70),
        "location": _plain(raw.get("location"), 45),
        "stage": _plain(raw.get("stage"), 35),
        "primary_category": raw["primary_category"] if isinstance(raw.get("primary_category"), str) else "",
        "topics": [_plain(item, 30) for item in topics[:3] if _plain(item, 30)],
        "impact": _bounded(raw.get("impact"), 5, 2),
        "novelty": _bounded(raw.get("novelty"), 3, 1),
        "evidence": _bounded(raw.get("evidence"), 3, 1),
        "material_update": bool(raw.get("material_update")),
    }


def same_event(left: dict, right: dict) -> bool:
    left_event, right_event = _key(left.get("event")), _key(right.get("event"))
    if not left_event or not right_event:
        return False
    left_entities = {_key(item) for item in left.get("entities", []) if _key(item)}
    right_entities = {_key(item) for item in right.get("entities", []) if _key(item)}
    shared_entities = left_entities & right_entities
    if left_entities and right_entities and not shared_entities:
        return False
    if left_event == right_event:
        return len(left_event) >= 6 or bool(shared_entities)
    event_similarity = SequenceMatcher(None, left_event, right_event).ratio()
    action_similarity = SequenceMatcher(
        None, _key(left.get("action")), _key(right.get("action"))
    ).ratio()
    # A broad shared topic or publisher name alone cannot join unrelated events.
    return bool(shared_entities and (
        event_similarity >= 0.64 or
        (action_similarity >= 0.70 and event_similarity >= 0.45)
    )) or (event_similarity >= 0.88 and min(len(left_event), len(right_event)) >= 8)


def _same_article_event(left: dict, right: dict) -> bool:
    """Use the source headlines when AI entity extraction disagrees across publishers."""
    left_title, right_title = _key(left.get("original_title") or left.get("title")), _key(
        right.get("original_title") or right.get("title")
    )
    if min(len(left_title), len(right_title)) < 8:
        return False
    if left_title == right_title:
        return True
    title_similarity = SequenceMatcher(None, left_title, right_title).ratio()
    left_event = _key(left["digest_signals"].get("event"))
    right_event = _key(right["digest_signals"].get("event"))
    if left_event == right_event and len(left_event) >= 14 and title_similarity >= 0.7:
        return True
    if title_similarity < 0.88 or min(len(left_title), len(right_title)) < 12:
        return False
    return SequenceMatcher(None, left_event, right_event).ratio() >= 0.7


def _rule_match(left: dict, right: dict) -> bool:
    original = left.get("canonical_url")
    if original and original == right.get("canonical_url"):
        return True
    return (same_event(left["digest_signals"], right["digest_signals"])
            or _same_article_event(left, right))


def group_events(articles: list[dict]) -> list[dict]:
    groups: list[dict] = []
    for article in articles:
        signal = article["digest_signals"]
        group = next((item for item in groups
                      if all(_rule_match(existing, article) and compatible(existing, article)
                             for existing in item["articles"])), None)
        if group is None:
            group = {"signal": signal, "articles": []}
            groups.append(group)
        group["articles"].append(article)
        _select_representative(group)
    return groups


def representative_key(article: dict) -> tuple:
    return (
        article["digest_signals"]["evidence"],
        bool(article.get("summary")),
        int(article.get("ingested_at") or 0),
        -article["id"],
    )


def _select_representative(group: dict) -> None:
    representative = max(group["articles"], key=representative_key)
    group["representative"] = representative
    group["signal"] = representative["digest_signals"]
    first = min(group["articles"], key=lambda a: (int(a.get("ingested_at") or 0), a["id"]))
    group["anchor_id"] = first["id"]
    group["event_id"] = f"article-{first['id']}"


def merge_reviewed_group(group: dict, other: dict) -> None:
    group["articles"].extend(other["articles"])
    _select_representative(group)


def _source_name(value: str) -> str:
    return _key(unicodedata.normalize("NFKC", local_short_source_name(value)))


def _article_link(article: dict) -> str:
    url = article.get("url") or ""
    return url if safe_absolute_http_url(url) or re.fullmatch(r"/#/article/[0-9-]+", url) else ""


def source_records(articles: list[dict]) -> tuple[list[dict], int]:
    """One display link per publisher, with connected syndication evidence counted once."""
    rows, names, domains, publishers = [], {}, {}, {}

    def root(parents, key):
        while parents[key] != key:
            key = parents[key]
        return key

    for article in sorted(articles, key=representative_key, reverse=True):
        domain = str(article.get("publisher_domain") or "").strip().lower()
        name = _plain(article.get("source"), 100)
        known = lookup_source_by_domain([domain]) if domain else None
        if known:
            name = known[0]
        if not name:
            continue
        index, name_key = len(rows), _source_name(name) or name.casefold()
        publishers[index] = index
        for known_sources, alias in ((names, name_key), (domains, domain)):
            if alias:
                existing = root(publishers, known_sources.setdefault(alias, index))
                current = root(publishers, index)
                publishers[max(current, existing)] = min(current, existing)
        rows.append((article, name))

    display, originals, independent = {}, {}, {}
    for index, (article, name) in enumerate(rows):
        publisher = root(publishers, index)
        url = _article_link(article)
        if publisher not in display or (url and not display[publisher]["url"]):
            display[publisher] = {"media": name, "article_id": article["id"], "url": url,
                                  "original_url": article.get("original_url") or ""}
        independent.setdefault(publisher, publisher)
        original = article.get("canonical_url")
        if original:
            other = originals.setdefault(original, publisher)
            independent[root(independent, publisher)] = root(independent, other)
        if wire := article.get("wire_source"):
            wire_name = _source_name(wire)
            key = root(publishers, names[wire_name]) if wire_name in names else wire_name
            independent.setdefault(key, key)
            independent[root(independent, publisher)] = root(independent, key)
    return list(display.values()), len({root(independent, key) for key in display})


def merge_event_groups(groups: list[dict], clusters: list[list[int]]) -> list[dict]:
    by_id = {group["representative"]["id"]: group for group in groups}
    absorbed = set()
    for primary, *duplicates in clusters:
        group = by_id[primary]
        for duplicate in duplicates:
            group["articles"].extend(by_id[duplicate]["articles"])
        absorbed.update(duplicates)
        _select_representative(group)
    return [group for key, group in by_id.items() if key not in absorbed]


def digest_quotas(weights: dict[str, int], limit: int = MAX_DIGEST_EVENTS) -> dict[str, int]:
    """Largest remainder allocation, breaking ties in the administrator's sort order."""
    total = sum(weights.values())
    if not total:
        return dict.fromkeys(weights, 0)
    quotas = {key: value * limit // total for key, value in weights.items()}
    order = sorted(weights, key=lambda key: weights[key] * limit % total, reverse=True)
    for key in order[:limit - sum(quotas.values())]:
        quotas[key] += 1
    return quotas


def rank_events(groups: list[dict], previous: list[dict], *, cutoff: int,
                max_events: int = MAX_DIGEST_EVENTS, min_score: int = MIN_EVENT_SCORE,
                min_events: int = 0, candidate_ids: set[int] | None = None,
                edition_quotas: dict[str, int] | None = None) -> list[dict]:
    for group in groups:
        group.pop("selection_basis", None)
        signal = group["signal"].copy()
        for field in ("impact", "novelty", "evidence"):
            signal[field] = max(article["digest_signals"][field] for article in group["articles"])
        signal["material_update"] = any(
            article["digest_signals"]["material_update"] for article in group["articles"]
        )
        group["signal"] = signal
        sources, independent = source_records(group["articles"])
        first_seen = min(int(item.get("ingested_at") or cutoff) for item in group["articles"])
        age_hours = max(0, (cutoff - first_seen) / 3600)
        freshness = 5 if age_hours <= 6 else 3 if age_hours <= 24 else 0
        base = signal["impact"] * 10 + signal["novelty"] * 5 + signal["evidence"] * 4 + freshness
        bonus = min(18, round(6 * math.log2(max(1, independent)), 3))
        group.update(score=base + bonus, base_score=base, source_bonus=bonus, sources=sources,
                     independent_sources=independent, publisher_count=len(sources))
        group["reason"] = ""
        if candidate_ids is not None and group["representative"]["id"] not in candidate_ids:
            group["reason"] = "outside semantic review"
        elif group.get("prior_coverage"):
            group["reason"] = "already covered"
        elif any(same_event(signal, old) for old in previous) and not signal["material_update"]:
            group["reason"] = "already covered"
        elif group["score"] < min_score and not (
            signal["impact"] >= 4 and signal["evidence"] >= 2
        ):
            group["reason"] = "below importance threshold"
    def rank_key(group):
        return (-group["score"], -group["independent_sources"],
                -int(group["representative"].get("ingested_at") or 0), group["anchor_id"])

    eligible = sorted((group for group in groups if not group["reason"]), key=rank_key)
    if edition_quotas is not None:
        # Apply the same caps to threshold picks and lower-scoring replacements.
        # Semantic review still sees the unrestricted shortlist.
        remaining = edition_quotas.copy()
        relative = sorted((g for g in groups if g["reason"] == "below importance threshold"),
                          key=rank_key)
        selected = []
        for group in eligible + relative:
            topic = group["signal"].get("primary_category")
            inherited = group["representative"].get("category")
            category = topic if topic in remaining else inherited
            group["primary_category"] = category
            group["category_source"] = "ai" if category == topic else "inherited"
            if not edition_quotas.get(category):
                group["reason"] = "outside digest categories"
            elif len(selected) >= max_events:
                group["reason"] = "daily limit"
            elif not remaining[category]:
                group["reason"] = "daily category limit"
            elif not group["reason"] or len(selected) < min_events:
                if group["reason"]:
                    group["selection_basis"] = "relative ranking"
                group["reason"] = ""
                group["quota_category"] = category
                remaining[category] -= 1
                selected.append(group)
        return sorted(selected, key=rank_key)

    selected = eligible[:max_events]
    for group in eligible[max_events:]:
        group["reason"] = "daily limit"
    if len(selected) < min(min_events, max_events):
        relative = sorted((group for group in groups if group["reason"] == "below importance threshold"),
                          key=rank_key)
        for group in relative[:min(min_events, max_events) - len(selected)]:
            group["reason"] = ""
            group["selection_basis"] = "relative ranking"
            selected.append(group)
    return sorted(selected, key=rank_key)


def prepare_digest_copy(events: list[dict], definitions: list[dict]) -> None:
    enabled = {item["category"]: item["label"] for item in definitions if item["category"] != "Uncategorized"}
    for group in events:
        category = group["representative"].get("category")
        candidates = sorted({a.get("category") for a in group["articles"]
                             if a.get("category") in enabled})
        group["category_candidates"] = candidates
        group["enabled_categories"] = enabled
        group["facts"], group["fact_conflicts"] = collect_facts(group["articles"])
        if group.get("quota_category"):
            continue
        fallback = category if category in enabled else "Uncategorized"
        group["primary_category"] = candidates[0] if len(candidates) == 1 else fallback
        group["category_source"] = "representative" if len(candidates) != 1 else "inherited"


def finish_digest_copy(events: list[dict], written: dict[int, dict]) -> None:
    for group in events:
        article = group["representative"]
        item = written.get(article["id"], {})
        facts = group["facts"]
        category = item.get("primary_category")
        if not group.get("quota_category") and len(group["category_candidates"]) > 1:
            if isinstance(category, str) and category in group["enabled_categories"]:
                group.update(primary_category=category, category_source="ai")
            else:
                group["category_fallback"] = "invalid category" if category else "writing result missing category"
        def chinese_copy(values, limit):
            for value in values:
                candidate = render_fact_text(_plain(value, 1600), facts)
                if candidate and len(candidate) <= limit and has_chinese(candidate):
                    return candidate
            return ""

        safe_title = chinese_copy((item.get("headline"), article.get("standard_title"),
                                   article.get("title")), 80)
        safe_summary = chinese_copy((item.get("sentence"), article.get("summary")), 240)
        group["headline"] = safe_title or (safe_summary if len(safe_summary) <= 80 else "")
        group["summary"] = safe_summary or safe_title
        group["no_chinese_copy"] = not (safe_title or safe_summary)


def event_record(group: dict) -> dict:
    article = group["representative"]
    keys = ("event_id", "headline", "summary", "primary_category", "score", "base_score",
            "source_bonus", "sources", "independent_sources", "publisher_count", "facts",
            "fact_conflicts", "prior_coverage", "category_candidates", "category_source",
            "category_fallback", "review", "position", "no_chinese_copy")
    facts = group.get("facts", [])
    # A headline or summary can contain unrelated dates. Only use an explicit
    # date in the cached event/action, or leave occurrence time unknown.
    event_dates = {value for kind, value, _, _, state in atoms(
        group["signal"].get("event", "") + "。 " + group["signal"].get("action", "")
    ) if kind == "date" and state == "reported"}
    dates = {f["value"] for f in facts if f["kind"] == "date" and f["status"] == "reported"
             and not f["disputed"] and f["value"] in event_dates}
    reported_date = next(iter(dates)) if len(dates) == 1 else None
    return {**group["signal"], **{key: group[key] for key in keys if key in group},
            "article_ids": sorted(a["id"] for a in group["articles"]),
            "representative_article_id": article["id"],
            "title": group.get("headline") or article.get("title"),
            "standard_title": article.get("standard_title"),
            "original_title": article.get("original_title"), "ingested_at": article.get("ingested_at"),
            "canonical_url": article.get("canonical_url"),
            "event_time": reported_date, "time_precision": (
                {1: "year", 2: "month-day", 3: "day"}[len(reported_date.split("-"))]
                if reported_date else None
            ),
            "progress": [f["value"] for f in facts if f["kind"] == "stage" and not f["disputed"]],
            "selection_basis": group.get("selection_basis", "threshold")}


def _markdown_text(text: str) -> str:
    return re.sub(r"([\\*\[\]`<>])", r"\\\1", text)


def render_digest(events: list[dict], definitions: list[dict], written: dict[int, dict]) -> str:
    sections: dict[str, list[str]] = {}
    for event in events:
        article = event["representative"]
        category = event.get("primary_category") or article.get("category") or "Uncategorized"
        if event.get("no_chinese_copy"):
            continue
        title = event.get("headline") or _plain(written.get(article["id"], {}).get("headline") or article.get("title"), 55)
        sentence = event.get("summary") or _plain(
            written.get(article["id"], {}).get("sentence") or article.get("summary") or article.get("title"), 125
        )
        links = " · ".join(
            f"[{_markdown_text(source['media'])}]({source['url']})"
            for source in event.get("sources", []) if source["url"]
        )
        if not links and (url := _article_link(article)):
            links = f"[原文]({url})"
        entry = f"**{_markdown_text(title)}：** {_markdown_text(sentence)}"
        if links:
            entry += f"　来源：{links}"
        sections.setdefault(category, []).append(entry)
    lines = []
    rendered_categories = set()
    for definition in definitions:
        entries = sections.get(definition["category"], [])
        if entries:
            lines.append(f"## {definition['label']}")
            lines.extend(f"{number}. {entry}" for number, entry in enumerate(entries, 1))
            rendered_categories.add(definition["category"])
    for category, entries in sections.items():
        if category in rendered_categories:
            continue
        lines.append(f"## {'待分类' if category == 'Uncategorized' else category}")
        lines.extend(f"{number}. {entry}" for number, entry in enumerate(entries, 1))
    return "\n".join(lines) if lines else "今日无高质量新闻可总结。"
