from collections import Counter

from bs4 import BeautifulSoup

import digest_engine as engine
import digest_review as review
from digest_facts import collect_facts, render_fact_text
from notifier import _render_daily_summary_email_body


def article(key, title, *, category="News", source=None, domain="", wire="", evidence=2):
    return {
        "id": key, "title": title, "summary": title,
        "source": source or f"媒体{key}", "category": category,
        "publisher_domain": domain, "wire_source": wire,
        "url": f"https://news.example.test/#/article/26-12-22-{key}",
        "ingested_at": 1000 + key,
        "digest_signals": engine.normalize_signals({"title": title}, {"impact": 5, "evidence": evidence}),
    }


def test_partial_review_retries_missing_items_and_blocks_a_roundup_bridge(monkeypatch):
    rows = [article(10, "峡湾公司调整新款电池供应安排"),
            article(12, "今日简报包括电池供应安排和仓储调整"),
            article(15, "峡湾公司将仓储业务搬至新园区"), article(16, "跨日转载此前供应安排")]
    groups = engine.group_events(rows)
    pairs = [(0, 1), (1, 2), (0, 2), (3, 4)]
    monkeypatch.setattr(review, "candidate_pairs", lambda *_: (pairs, [{"id": i} for i in range(1, 5)]))
    past = {"event_id": "article-8", "representative_article_id": 8,
            "digest_date": "2026-12-21", "title": "峡湾公司调整新款电池供应安排"}
    requested = Counter()

    def compare(batch, _timeout):
        result = []
        for row in batch:
            key = row["id"]
            requested[key] += 1
            if key == 2:
                result += [{"id": key, "verdict": "same_progress"},
                           {"id": key, "verdict": "different_progress"}, {"id": 99, "verdict": "same_progress"}]
            else:
                result.append({"id": key, "verdict": "same_progress" if key != 3 else "different_progress"})
        return result

    audited, stats = review.review_events(groups, groups, [past], compare,
                                           review.ReviewBudget(batch=2, workers=1))
    assert requested == {1: 1, 2: 2, 3: 1, 4: 1}
    assert stats["state"] == "partial" and stats["reviewed_pairs"] == 3 and stats["retries"] == 1
    selected = engine.rank_events(audited, [], cutoff=2000, min_events=60)
    assert sorted(sorted(a["id"] for a in g["articles"]) for g in selected) == [[10, 12], [15]]
    assert audited[-1]["prior_coverage"]["digest_date"] == "2026-12-21"

    groups = engine.group_events(rows[:3])
    monkeypatch.setattr(review, "candidate_pairs", lambda *_: (pairs[:3], [{"id": i} for i in range(1, 4)]))
    result, stats = review.review_events(groups, groups, [],
        lambda batch, _: [{"id": row["id"], "verdict": "different_progress" if row["id"] == 3 else "same_progress"}
                          for row in batch])
    assert len(result) == 2 and stats["blocked_merges"] == 1


def test_neighbors_use_cached_summary_across_category_and_beyond_shortlist():
    first = article(1, "星河发布海岸储能方案", category="Tech")
    second = article(2, "Galaxy confirms Shoreline", category="Biz")
    second["summary"] = "星河发布海岸储能方案，将建造沿岸一系列电池设施。"
    irrelevant = article(3, "铁路试行无纸化车票")
    groups = engine.group_events([first, second, irrelevant])
    pairs, payload = review.candidate_pairs(groups, groups[:1], [], review.ReviewBudget())
    assert pairs[0] == (0, 1)
    assert payload[0]["right"]["title"] == second["title"]


def test_stage_guard_prevents_merge_and_conflicting_directions_drop_to_fallback():
    rows = [article(1, "参议院通过海湾港口法案"), article(2, "两院通过海湾港口法案")]
    for row in rows:
        row["digest_signals"]["event"] = "海湾港口法案通过审议"
    assert len(engine.group_events(rows)) == 2

    models = [article(6, "星河公司第2期公布重点芯片1号版"),
              article(7, "星河公司第2期公布重点芯片2号版")]
    for item in models:
        item["digest_signals"]["event"] = "星河公司公布重点芯片"
    assert len(engine.group_events(models)) == 2

    row = article(3, "商超网购已恢复")
    row["summary"] = "这家商超网购仍暂停。"
    facts, conflicts = collect_facts([row])
    assert conflicts and {"suspended", "resumed"} <= set(conflicts[0]["values"])
    assert render_fact_text("网购已恢复。", facts) is None
    assert render_fact_text("具体开放情况以商家公告为准。", facts)


def test_sources_are_canonical_and_wire_copies_share_independence():
    rows = [
        article(1, "海湾港口开启测试", source="Reuters", domain="reuters.com"),
        article(2, "海湾港口开启测试", source="路透社", domain="reuters.com"),
        article(3, "海湾港口开启测试", source="甲报", wire="路透社", category="Tech", evidence=1),
        article(4, "海湾港口开启测试", source="乙报", evidence=1),
    ]
    selected = engine.rank_events(engine.group_events(rows), [], cutoff=2000)
    assert len(selected) == 1
    group = selected[0]
    assert group["event_id"] == "article-1" and group["representative"]["id"] == 2
    assert group["publisher_count"] == 3 and group["independent_sources"] == 2
    assert group["score"] == group["base_score"] + 6
    definitions = [{"category": "News", "label": "政经"}, {"category": "Tech", "label": "科技"}]
    engine.prepare_digest_copy(selected, definitions)
    engine.finish_digest_copy(selected, {2: {"primary_category": "Tech", "headline": "港口开启测试"}})
    text = engine.render_digest(selected, definitions, {})
    assert text.startswith("## 科技\n1.") and engine.event_record(group)["primary_category"] == "Tech"
    html = BeautifulSoup(_render_daily_summary_email_body(text), "html.parser")
    assert [a.text for a in html.select("a")] == ["路透社", "乙报", "甲报"]
    assert all(a["href"].startswith("https://news.example.test") for a in html.select("a"))
    engine.prepare_digest_copy(selected, definitions)
    engine.finish_digest_copy(selected, {2: {"primary_category": "Unknown"}})
    assert group["primary_category"] == "News" and group["category_fallback"]


def test_equal_duration_values_and_slot_validation():
    first = article(1, "法院判处他35年5个月监禁")
    second = article(2, "法院判处他425个月监禁")
    facts, conflicts = collect_facts([first, second])
    assert conflicts == []
    duration = next(f for f in facts if f["unit"] == "月")
    assert duration["value"] == "425" and duration["article_ids"] == [1, 2]
    assert render_fact_text("刑期为{" + duration["key"] + "}。", facts, require_slots=True) == "刑期为35年5个月。"
    assert render_fact_text("刑期为426个月。", facts, require_slots=True) is None
    assert render_fact_text("刑期为{f99}。", facts) is None


def test_editorial_review_merges_different_angles_and_preserves_a_distinct_stage():
    rows = [
        article(1, "特朗普表示将签署芯片出口管制法案"),
        article(2, "美国总统不会否决芯片出口限制法案", category="Tech"),
        article(3, "出口限制涉及先进光刻设备", category="Biz"),
        article(4, "特朗普已签署芯片出口管制法案"),
        article(5, "港口工人和雇主达成新协议"),
    ]
    for row in rows[:4]:
        row["summary"] = "报道涉及国会审议的先进芯片出口法案。"
    groups = engine.group_events(rows)
    selected = engine.rank_events(groups, [], cutoff=2000, max_events=4)
    defs = [{"category": key, "label": key} for key in ("Biz", "Tech", "News")]
    engine.prepare_digest_copy(selected, defs)
    engine.finish_digest_copy(selected, {})
    # The joint review can see the same progress across categories.
    selected_by_id = {group["representative"]["id"]: group for group in groups}
    selected = [selected_by_id[key] for key in (1, 2, 3, 4)]
    for group in selected:
        engine.prepare_digest_copy([group], defs)
        engine.finish_digest_copy([group], {})

    invalid, stats = review.review_digest_selection(groups, selected, lambda *_: [
        {"ids": [1, 4], "relation": "duplicate"},
        {"ids": [2, 99], "relation": "reaction"},
    ])
    assert invalid == groups and stats["rejected"] == 2

    final, stats = review.review_digest_selection(groups, selected, lambda *_: [
        {"ids": [1, 2, 3], "relation": "complementary", "reason": "同一法案的待签阶段及适用设备"},
    ])
    ranked = engine.rank_events(final, [], cutoff=2000, min_events=4)
    assert stats["merges"] == 2 and len(ranked) == 3
    combined = next(group for group in ranked if group["event_id"] == "article-1")
    assert {row["id"] for row in combined["articles"]} == {1, 2, 3}
    assert combined["publisher_count"] == 3
    assert {row["event_id"] for row in ranked} == {"article-1", "article-4", "article-5"}
    assert combined["review"]["editorial"][0]["relation"] == "complementary"
