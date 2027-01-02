import datetime as dt
import sqlite3
import json
import pytest

from ai_service import AIService
import digest_engine as engine
import fetcher
import web_server


BEIJING = dt.timezone(dt.timedelta(hours=8))


def article(article_id, source, event, impact=3, *, ingested_at=1000, entity="A"):
    return {
        "id": article_id, "title": event, "source": source, "category": "News",
        "summary": f"{source}报道，{event}。", "url": f"https://example.com/{article_id}",
        "ingested_at": ingested_at,
        "digest_signals": engine.normalize_signals({"title": event}, {
            "event": event, "entities": [entity], "action": "发布", "impact": impact,
            "novelty": 2, "evidence": 2,
        }),
    }


def test_independent_coverage_and_major_single_source_both_qualify():
    articles = [
        article(1, "甲报", "A发布重大决定", 3),
        article(2, "乙报", "A发布重大决定", 3),
        article(3, "丙报", "B发生重大变化", 5, entity="B"),
    ]
    groups = engine.group_events(articles)
    selected = engine.rank_events(groups, [], cutoff=2000)
    assert len(groups) == len(selected) == 2
    assert any(g["publisher_count"] == 2 for g in selected)
    assert any(g["publisher_count"] == 1 and g["signal"]["impact"] == 5 for g in selected)


def test_generic_topic_does_not_merge_distinct_entities_and_prior_event_is_skipped():
    left = article(1, "甲报", "A发布新模型", entity="A")
    right = article(2, "乙报", "B发布新模型", impact=4, entity="B")
    groups = engine.group_events([left, right])
    assert len(groups) == 2
    selected = engine.rank_events(groups, [left["digest_signals"]], cutoff=2000)
    assert [g["representative"]["id"] for g in selected] == [2]
    assert groups[0]["reason"] == "already covered"


def test_identical_generic_ai_event_does_not_merge_unrelated_articles():
    left = article(1, "甲报", "A公司公布财报", entity="A公司")
    right = article(2, "乙报", "B公司公布财报", entity="B公司")
    left["digest_signals"]["event"] = right["digest_signals"]["event"] = "公司公布财报"
    assert len(engine.group_events([left, right])) == 2
    left["digest_signals"]["entities"] = []
    right["digest_signals"]["entities"] = []
    left["digest_signals"]["event"] = right["digest_signals"]["event"] = "新闻"
    assert len(engine.group_events([left, right])) == 2


def test_cross_source_headlines_merge_when_extracted_entities_disagree():
    left = article(1, "甲报", "星河公司发布新一代芯片", entity="星河公司")
    right = article(2, "乙报", "星河公司发布新一代芯片", entity="星河芯片")
    left["digest_signals"]["event"] = "星河发布新一代芯片"
    right["digest_signals"]["event"] = "星河公司推出新一代芯片"
    groups = engine.group_events([left, right])
    assert len(groups) == 1
    assert {item["source"] for item in groups[0]["articles"]} == {"甲报", "乙报"}
    assert engine.rank_events(groups, [], cutoff=2000)[0]["publisher_count"] == 2


def test_cross_source_similar_headlines_merge_but_distinct_events_remain():
    left = article(1, "甲报", "星河公司正式发布新一代芯片", entity="星河公司")
    right = article(2, "乙报", "星河公司发布了新一代芯片", entity="芯片项目")
    unrelated = article(3, "丙报", "星河公司宣布关闭芯片项目", entity="星河公司")
    right["digest_signals"]["event"] = "星河公司推出新一代芯片"
    unrelated["digest_signals"]["action"] = "关闭"
    groups = engine.group_events([left, right, unrelated])
    assert [[item["id"] for item in group["articles"]] for group in groups] == [[1, 2], [3]]


def test_matching_specific_event_merges_different_source_wording():
    left = article(1, "甲报", "星河公司宣布新一代芯片开始量产", entity="星河公司")
    right = article(2, "乙报", "星河公司新一代芯片已开始量产", entity="芯片项目")
    left["digest_signals"]["event"] = right["digest_signals"]["event"] = "星河公司新一代芯片已开始量产"
    assert len(engine.group_events([left, right])) == 1


def test_model_groups_paraphrased_events_across_categories_and_leaves_later_event_separate(monkeypatch):
    launch = article(1, '甲报', '星河公司发布新一代芯片', entity='星河公司')
    paraphrase = article(2, '乙报', 'Galaxy unveils next-gen processors', entity='Galaxy')
    paraphrase['category'] = 'Tech'
    later = article(3, '丙报', '星河公司撤回该芯片并宣布召回', entity='星河公司')
    later['digest_signals']['action'] = '召回'
    groups = engine.group_events([launch, paraphrase, later])
    assert len(groups) == 3
    service = AIService(api_key='unused', endpoint='https://example.test', model='mock')

    def chat(messages, **kwargs):
        assert {item['id'] for item in json.loads(messages[1]['content'])} == {1, 2, 3}
        return '{"duplicates":[[2,1]]}'

    monkeypatch.setattr(service, 'chat', chat)
    merged = engine.merge_event_groups(groups, service.cluster_digest_events(groups))
    ranked = engine.rank_events(merged, [], cutoff=2000, min_events=2)
    assert {frozenset(row['id'] for row in group['articles']) for group in ranked} == {
        frozenset({1, 2}), frozenset({3}),
    }
    assert ranked[0]['publisher_count'] == 2


@pytest.mark.parametrize('response', ['{"duplicates":[[1,99]]}', '{"duplicates":[[1,2],[2,1]]}',
                                      '{"duplicates":[[true,2]]}', '{"duplicates":[[1,1]]}'])
def test_semantic_dedup_rejects_unknown_overlapping_and_invalid_ids(monkeypatch, response):
    service = AIService(api_key='unused', endpoint='https://example.test', model='mock')
    monkeypatch.setattr(service, 'chat', lambda *args, **kwargs: response)
    groups = engine.group_events([article(1, '甲', '第一起事件'), article(2, '乙', '另一件新闻')])
    with pytest.raises(ValueError, match='invalid duplicate event IDs'):
        service.cluster_digest_events(groups)


def test_relative_ranking_fills_requested_count_even_with_low_scores():
    reliable = article(1, "甲报", "机构A发布消息", impact=2, entity="机构A")
    fallback = article(2, "乙报", "机构B发布消息", impact=2, entity="机构B")
    for item in (reliable, fallback):
        item["digest_signals"].update({"novelty": 1, "evidence": 1})
    fallback["digest_signal_fallback"] = True
    selected = engine.rank_events(
        engine.group_events([reliable, fallback]), [], cutoff=1000, min_events=2,
    )
    assert [group["representative"]["id"] for group in selected] == [1, 2]
    assert all(group["selection_basis"] == "relative ranking" for group in selected)


def test_relative_ranking_still_excludes_unchanged_previous_events():
    articles = [article(i, f"来源{i}", f"机构{i}发布消息", impact=0, entity=f"机构{i}")
                for i in range(1, 4)]
    selected = engine.rank_events(
        engine.group_events(articles), [articles[0]["digest_signals"]],
        cutoff=1000, min_events=60,
    )
    assert [group["representative"]["id"] for group in selected] == [2, 3]


def test_low_signal_coverage_does_not_cache_a_two_item_daily_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "NEWS_DB", str(tmp_path / "absent.db"))
    monkeypatch.setattr(web_server, "_digest_category_definitions", lambda: [
        {"category": "News", "label": "政经新闻", "digest_weight": 100}])
    rows = []
    for article_id in range(1, 21):
        row = article(article_id, f"来源{article_id}", f"机构{article_id}发布消息", 5)
        row["digest_signals"] = row["digest_signals"] if article_id <= 2 else None
        rows.append(row)

    class EmptyService:
        def __init__(self, **_kwargs):
            pass

        def batch_digest_signals(self, _articles):
            return {}

    monkeypatch.setattr(web_server, "AIService", EmptyService)
    monkeypatch.setattr(web_server, "_note_system_ai_success", lambda: None)
    monkeypatch.setattr(web_server, "_fetch_articles_by_date", lambda *_args, **_kwargs: rows)
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {
        "enabled": True, "api_key": "key", "endpoint": "https://example.com", "model": "test",
    })
    assert web_server._generate_daily_summary_global("2026-09-23") is None
    assert "signal coverage too low" in web_server._daily_summary_last_error


def test_one_failed_signal_batch_does_not_block_cached_daily_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "NEWS_DB", str(tmp_path / "absent.db"))
    rows = [article(i, f"来源{i}", f"机构{i}发布消息", impact=2, entity=f"机构{i}")
            for i in range(1, 101)]
    rows[-1]["digest_signals"] = None

    class PartialService:
        def __init__(self, **_kwargs):
            pass

        def batch_digest_signals(self, _articles):
            raise RuntimeError("temporary provider error")

        def write_digest_events(self, _events):
            return {}

    monkeypatch.setattr(web_server, "AIService", PartialService)
    monkeypatch.setattr(web_server, "_note_system_ai_success", lambda: None)
    monkeypatch.setattr(web_server, "_fetch_articles_by_date", lambda *_args, **_kwargs: rows)
    monkeypatch.setattr(web_server, "_digest_category_definitions", lambda: [
        {"category": "News", "label": "政经新闻", "digest_weight": 100},
    ])
    monkeypatch.setattr(web_server, "_previous_digest_signals", lambda _date: [])
    monkeypatch.setattr(web_server, "_save_daily_summary_global_cache", lambda *_args: True)
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {
        "enabled": True, "api_key": "key", "endpoint": "https://example.com", "model": "test",
    })
    result = web_server._generate_daily_summary_global("2026-09-23")
    assert result is not None
    assert result["stats"]["signal_fallbacks"] == 1
    assert result["stats"]["digest_item_count"] == 60


def test_high_volume_digest_uses_relative_ranking_after_valid_signals(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "NEWS_DB", str(tmp_path / "absent.db"))
    rows = [article(i, f"来源{i}", f"机构{i}发布消息", impact=2, entity=f"机构{i}")
            for i in range(1, 101)]
    _start, cutoff = web_server._digest_window("2026-09-23")
    for index, row in enumerate(rows):
        row["category"] = ("News", "Tech", "Biz")[index % 3]
        row["ingested_at"] = cutoff - 60
        row["digest_signals"].update({"novelty": 1, "evidence": 1})

    class Writer:
        def __init__(self, **_kwargs):
            pass

        def write_digest_events(self, _events):
            return {}

    monkeypatch.setattr(web_server, "AIService", Writer)
    monkeypatch.setattr(web_server, "_note_system_ai_success", lambda: None)
    monkeypatch.setattr(web_server, "_fetch_articles_by_date", lambda *_args, **_kwargs: rows)
    monkeypatch.setattr(web_server, "_digest_category_definitions", lambda: [
        {"category": "News", "label": "政经新闻", "digest_weight": 40},
        {"category": "Tech", "label": "科技动态", "digest_weight": 40},
        {"category": "Biz", "label": "商业聚焦", "digest_weight": 20},
    ])
    monkeypatch.setattr(web_server, "_previous_digest_signals", lambda _date: [])
    monkeypatch.setattr(web_server, "_save_daily_summary_global_cache", lambda *_args: True)
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {
        "enabled": True, "api_key": "key", "endpoint": "https://example.com", "model": "test",
    })
    result = web_server._generate_daily_summary_global("2026-09-23")
    assert result["stats"]["articles_after_dedup"] == 100
    assert result["stats"]["digest_item_count"] == 60
    assert result["stats"]["relative_ranked_events"] == 60


def test_dynamic_sections_number_from_one_and_limit_to_sixty():
    articles = [article(i, f"来源{i}", f"机构{i}发布决定", 5, entity=f"机构{i}")
                for i in range(1, 65)]
    groups = engine.group_events(articles)
    selected = engine.rank_events(groups, [], cutoff=2000)
    assert len(selected) == 60
    assert sum(g["reason"] == "daily limit" for g in groups) == 4
    articles[1]["category"] = "Tech"
    text = engine.render_digest(selected[:2], [
        {"category": "News", "label": "新闻"},
        {"category": "Tech", "label": "技术"},
    ], {})
    assert "## 新闻\n1." in text
    assert "## 技术\n1." in text


def test_selected_unclassified_event_is_rendered():
    item = article(1, "新来源", "机构发布重要决定", 5)
    item["category"] = "Uncategorized"
    selected = engine.rank_events(engine.group_events([item]), [], cutoff=2000)
    text = engine.render_digest(selected, [{"category": "News", "label": "政经新闻"}], {})
    assert "## 待分类\n1." in text


@pytest.mark.parametrize("prefix,tail", [
    ("甲" * 239 + "。", "后续。"),
    ("商户称：“销量增长了3.5%。”记者问：是否会扩产？", "成本为1.25万元，" + "乙" * 240),
    ("报告发布。", "发言人称：“计划已获批。" + "丙" * 240 + "。”"),
    ("", "甲" * 240 + "。后续短句。"),
    ("", "“" + "甲" * 238 + "。”"),
    ("", "首句有3.14万元，" + "乙" * 260),
], ids=["exact-limit", "quoted", "open-quote", "long-first", "closing-quote", "decimal"])
def test_long_source_keeps_only_complete_opening_sentences(prefix, tail):
    row = article(1, "甲报", "情况通报")
    row["summary"] = prefix + tail
    assert engine.source_summary(row) == prefix


@pytest.mark.parametrize("body", ["", None, "   ", "港口恢复运营。", "港口 恢复运营！", "英文" + "x" * 100,
                                  "长" * 241, "待核实的值为{f99}。"])
def test_empty_or_title_only_copy_is_not_rendered(body):
    row = article(1, "甲报", "港口恢复运营", 5)
    row["summary"] = body
    selected = engine.rank_events(engine.group_events([row]), [], cutoff=2000)
    engine.prepare_digest_copy(selected, [])
    engine.finish_digest_copy(selected, {1: {"headline": "港口复运", "sentence": row["title"] + "。"}})
    group, = selected
    assert group["no_chinese_copy"] and not group["summary"]
    assert row["title"] not in engine.render_digest(selected, [], {})


def test_invalid_ai_copy_uses_another_source_without_revalidating_verbatim_text():
    first, second = [article(i, f"媒体{i}", "海湾港口恢复运营", 5) for i in (1, 2)]
    first["summary"] = "长" * 241
    second["summary"] = "港务局[通告]称，客运航线已重开。" + "长" * 241
    selected = engine.rank_events(engine.group_events([first, second]), [], cutoff=2000)
    engine.prepare_digest_copy(selected, [])
    engine.finish_digest_copy(selected, {1: {"sentence": "已有999人抵达。"}})
    group, = selected
    assert group["representative"] is first
    assert group["summary"] == "港务局[通告]称，客运航线已重开。"
    assert not group["no_chinese_copy"]


@pytest.mark.parametrize("has_body", [False, True])
def test_bodyless_entries_do_not_enter_snapshot_or_history(tmp_path, monkeypatch, has_body):
    path = tmp_path / "digest.db"
    path.touch()
    day = "2026-12-28"
    rows = [article(1, "甲报", "空稿标题", 5), article(2, "乙报", "港口开放", 4)]
    rows[0]["summary"] = None
    rows[1]["summary"] = "客运码头今日已恢复运营。" if has_body else "港口开放。"

    class Editor:
        def write_digest_events(self, groups):
            return {g["anchor_id"]: {"headline": g["representative"]["title"]} for g in groups}

        def review_digest_selection(self, events):
            return []

    monkeypatch.setattr(web_server, "NEWS_DB", str(path))
    monkeypatch.setattr(web_server, "_digest_ai_service", lambda *_: Editor())
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {"enabled": True, "api_key": "test"})
    monkeypatch.setattr(web_server, "_fetch_articles_by_date", lambda *_, **kw: rows)
    monkeypatch.setattr(web_server, "_digest_category_definitions", lambda: [
        {"category": "News", "label": "新闻", "digest_weight": 100}])
    result = web_server._generate_daily_summary_global(day)
    if not has_body:
        assert result is None and "没有可发布的新闻" in web_server._daily_summary_last_error
        assert web_server._load_finalized_digest(day) is None
        return
    assert "空稿标题" not in result["summary"] and "1. **港口开放" in result["summary"]
    assert result["stats"]["digest_item_count"] == result["stats"]["selected_events"] == 1
    snapshot = web_server._load_finalized_digest(day)
    assert snapshot["event_ids"] == snapshot["visible_event_ids"] == ["article-2"]
    assert snapshot["events"][0]["position"] == 1
    assert [e["event_id"] for e in web_server._previous_digest_signals("2026-12-29")] == ["article-2"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT selected, reason FROM daily_digest_events WHERE representative_article_id=1"
                          ).fetchone() == (0, "no usable summary")


def test_beijing_cutoff_and_shared_category_mapping(tmp_path, monkeypatch):
    db_path = tmp_path / "news.db"
    monkeypatch.setattr(fetcher, "DB_FILE", db_path)
    monkeypatch.setattr(web_server, "NEWS_DB", str(db_path))
    conn = fetcher.init_db()
    conn.execute("INSERT INTO source_categories (source, category, status) VALUES ('甲报', 'Tech', 'manual')")
    start, cutoff = web_server._digest_window("2026-09-23")
    assert cutoff == int(dt.datetime(2026, 9, 23, 21, tzinfo=BEIJING).timestamp())
    for article_id, seen in [(1, start), (2, cutoff - 1), (3, cutoff)]:
        conn.execute("INSERT INTO articles "
                     "(id, title, source, group_source, date, timestamp, ingested_at) "
                     "VALUES (?, ?, '甲报', '甲报', '2026-09-22', ?, ?)",
                     (article_id, f"新闻{article_id}", seen, seen))
    conn.commit()
    conn.close()
    monkeypatch.delenv("RAYNEWS_PUBLIC_URL", raising=False)
    rows = web_server._fetch_articles_by_date("2026-09-23")
    assert [r["id"] for r in rows] == [1, 2]
    assert all(r["category"] == "Tech" for r in rows)
    assert rows[0]["url"] == "/#/article/26-09-22-1"
    monkeypatch.setenv("RAYNEWS_PUBLIC_URL", "https://reader.example.test:8443/")
    assert web_server._fetch_articles_by_date("2026-09-23")[0]["url"] == (
        "https://reader.example.test:8443/#/article/26-09-22-1"
    )
    assert [r["id"] for r in web_server._fetch_articles_by_date("2026-09-24")] == [3]


@pytest.mark.parametrize("fallback", [False, True])
def test_generation_persists_selected_and_rejected_events(tmp_path, monkeypatch, fallback):
    db_path = tmp_path / "news.db"
    monkeypatch.setattr(fetcher, "DB_FILE", db_path)
    monkeypatch.setattr(web_server, "NEWS_DB", str(db_path))
    conn = fetcher.init_db()
    conn.execute("UPDATE source_category_definitions SET digest_weight=25 WHERE is_system=0")
    start, _ = web_server._digest_window("2026-09-23")
    for article_id, source, title in [
        (1, "甲报", "A公司公布重大决定"),
        (2, "乙报", "A公司公布重大决定"),
        (3, "丙报", "普通消息"),
        (4, "丁报", "重大决定获董事会批准"),
    ]:
        conn.execute("INSERT INTO articles "
                     "(id, title, source, group_source, date, timestamp, ingested_at, summary) "
                     "VALUES (?, ?, ?, ?, '2026-09-23', ?, ?, ?)",
                     (article_id, title, source, source, start + 100, start + 100, title))
    conn.commit()
    conn.close()

    class FakeService:
        def __init__(self, **kwargs):
            pass

        def batch_digest_signals(self, articles):
            return {item["id"]: {
                "event": item["title"], "entities": ["A公司"] if item["id"] < 3 else [],
                "primary_category": "Biz", "action": "公布", "impact": 4 if item["id"] < 3 else 1,
                "novelty": 2 if item["id"] < 3 else 0,
                "evidence": 2 if item["id"] < 3 else 1,
            } for item in articles}

        def write_digest_events(self, events):
            return {g["representative"]["id"]: {
                "headline": "重大决定", "sentence": "A公司表示，董事会批准了该决定。"
            } for g in events}

        def compare_digest_pairs(self, pairs):
            if fallback:
                raise ValueError("invalid deduplication result")
            return [{"id": pair["id"], "verdict": "same_progress"
                     if {pair["left"]["title"], pair["right"]["title"]}
                     == {"A公司公布重大决定", "重大决定获董事会批准"} else "different_progress"}
                    for pair in pairs]

    monkeypatch.setattr(web_server, "AIService", FakeService)
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {
        "enabled": True, "api_key": "key", "endpoint": "https://example.com",
        "model": "test", "provider_type": "openai",
    })
    result = web_server._generate_daily_summary_global("2026-09-23")
    assert result["stats"]["total_articles"] == 4
    expected_count = 3 if fallback else 2
    assert result["stats"]["events"] == expected_count
    assert result["stats"]["selected_events"] == expected_count
    assert result["stats"]["semantic_review_candidates"] == 3
    assert result["stats"]["semantic_merges"] == (0 if fallback else 1)
    assert result["stats"]["semantic_dedup_fallback"] is fallback
    assert result["stats"]["event_selection_scope"] == "all_rule_grouped_events"
    snapshot = web_server._load_finalized_digest("2026-09-23")
    assert snapshot["state"] == "finalized" and len(snapshot["events"]) == expected_count
    assert [event["position"] for event in snapshot["events"]] == list(range(1, expected_count + 1))
    assert "重大决定" in result["summary"]
    with sqlite3.connect(db_path) as check:
        audit = check.execute("SELECT selected, reason FROM daily_digest_events ORDER BY selected DESC").fetchall()
        assert audit == [(1, "")] * expected_count
        records = [json.loads(row[0]) for row in check.execute("SELECT event_json FROM daily_digest_events")]
        combined_ids = {1, 2} if fallback else {1, 2, 4}
        assert any(set(record["article_ids"]) == combined_ids and record["publisher_count"] == len(combined_ids)
                   for record in records)
        assert check.execute("SELECT COUNT(*) FROM ai_results WHERE digest_signals_json IS NOT NULL").fetchone()[0] == 4
    assert web_server._generate_daily_summary_global("2026-09-23")["summary"] == result["summary"]


def test_upsert_preserves_first_ingestion_time(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "DB_FILE", tmp_path / "news.db")
    conn = fetcher.init_db()
    fetcher.upsert_articles(conn, [{"id": 31, "title": "初稿", "source": "甲报",
                                   "timestamp": 100, "ingested_at": 500}], sync_sources=False)
    fetcher.upsert_articles(conn, [{"id": 31, "title": "更新", "source": "甲报",
                                   "timestamp": 100, "ingested_at": 900}], sync_sources=False)
    assert conn.execute("SELECT title, ingested_at FROM articles WHERE id = 31").fetchone()[:] == ("更新", 500)
    conn.close()


def test_article_summary_produces_signals_in_one_ai_call(monkeypatch):
    service = AIService("key", "https://example.com", "test")
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(messages)
        return json.dumps({"summary": "摘要", "signals": {
            "event": "A发布决定", "impact": 4, "entities": ["A"]
        }})

    monkeypatch.setattr(service, "chat", fake_chat)
    summary, signals = service.summarize_with_signals("正文", "标题")
    assert summary == "摘要"
    assert signals["impact"] == 4
    assert len(calls) == 1


def test_article_summary_falls_back_when_model_ignores_json(monkeypatch):
    service = AIService("key", "https://example.com", "test")
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(kwargs["max_tokens"] if "max_tokens" in kwargs else None)
        return "普通文本" if len(calls) == 1 else "可用的文章摘要"

    monkeypatch.setattr(service, "chat", fake_chat)
    summary, signals = service.summarize_with_signals("文章正文", "标题")
    assert (summary, signals) == ("可用的文章摘要", {})
    assert len(calls) == 2
    assert calls[0] >= 2000
    assert calls[1] is None


def test_failed_article_summary_retries_only_within_recent_window(tmp_path, monkeypatch):
    db_path = tmp_path / "news.db"
    monkeypatch.setattr(fetcher, "DB_FILE", db_path)
    monkeypatch.setattr(web_server, "NEWS_DB", str(db_path))
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    conn = fetcher.init_db()
    for article_id, ingested_at in (
        (1, now - 2 * 86400),  # Old failure: never backfill it.
        (2, now - 2 * 86400),  # Old article without a failure is also excluded.
        (3, now - 7200),      # Recent, not yet summarized.
        (4, now - 3600),      # Recent failure past the retry backoff.
        (5, now - 1800),      # Recent failure still in backoff.
    ):
        conn.execute(
            "INSERT INTO articles (id, title, source, group_source, ingested_at, body_html) "
            "VALUES (?, '标题', '来源', '来源', ?, '<p>正文</p>')",
            (article_id, ingested_at),
        )
    conn.commit()
    conn.close()
    assert web_server._init_ai_results_table()
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO ai_results (article_id, summary_error, summary_error_at) "
            "VALUES (?, 'temporary failure', datetime('now', ?))",
            ((1, '-7 hours'), (4, '-7 hours'), (5, '-1 hour')),
        )
    assert [row["id"] for row in web_server._fetch_unsummarized_articles()] == [3, 4]


def test_empty_batch_signal_response_is_an_ai_failure(monkeypatch):
    service = AIService("key", "https://example.com", "test")
    monkeypatch.setattr(service, "chat", lambda *_args, **_kwargs: '{"items":[]}')
    with pytest.raises(ValueError, match="no usable digest signals"):
        service.batch_digest_signals([{"id": 1, "title": "消息"}])


def test_editorial_merge_rewrites_only_changed_and_refilled_events(tmp_path, monkeypatch):
    day = "2026-09-23"
    rows = [
        article(1, "甲报", "总统拟签署芯片出口限制法案", 5),
        article(2, "乙报", "总统不会否决新出口管制立法", 4, entity="白宫"),
        article(3, "丙报", "航运工人与雇主达成新协议", 3, entity="航运"),
        article(4, "丁报", "储能项目公布用地安排", 2, entity="储能项目"),
    ]
    reviewed, written, saved = [], [], {}

    class Service:
        def __init__(self, **kwargs):
            pass

        def compare_digest_pairs(self, pairs):
            return [{"id": pair["id"], "verdict": "insufficient_evidence"} for pair in pairs]

        def write_digest_events(self, groups):
            output = {}
            for group in groups:
                members = tuple(sorted(row["id"] for row in group["articles"]))
                written.append(members)
                row = group["representative"]
                output[row["id"]] = {"headline": row["title"], "sentence": row["summary"]}
            return output

        def review_digest_selection(self, events):
            reviewed.append({row["id"] for row in events})
            return [{"ids": [1, 2], "relation": "duplicate"}] if len(reviewed) == 1 else []

    def store(_day, _summary, _, stats, groups):
        saved.update({group["event_id"]: engine.event_record(group) for group in groups})
        assert stats["snapshot"]["event_ids"] == ["article-1", "article-3", "article-4"]
        return True

    monkeypatch.setattr(web_server, "AIService", Service)
    monkeypatch.setattr(web_server, "NEWS_DB", str(tmp_path / "absent.db"))
    monkeypatch.setattr(web_server, "_note_system_ai_success", lambda: None)
    monkeypatch.setattr(web_server, "_fetch_articles_by_date", lambda *_, **_kw: rows)
    monkeypatch.setattr(web_server, "_previous_digest_signals", lambda _: [])
    monkeypatch.setattr(web_server, "_save_daily_summary_global_cache", store)
    monkeypatch.setattr(web_server, "_digest_category_definitions", lambda: [{"category": "News", "label": "政经", "digest_weight": 100}])
    monkeypatch.setattr(web_server, "get_system_ai_config", lambda: {
        "enabled": True, "api_key": "test", "endpoint": "https://example.test", "model": "test",
    })
    rank_events = web_server.rank_events

    def edition(segments, before, **kwargs):
        if "max_events" not in kwargs:
            kwargs.update(max_events=3, min_events=3)
        return rank_events(segments, before, **kwargs)

    monkeypatch.setattr(web_server, "rank_events", edition)
    result = web_server._generate_daily_summary_global(day)
    assert result["stats"]["editorial_review"][0]["merges"] == 1
    assert reviewed == [{1, 2, 3}, {1, 3, 4}]
    assert written == [(1,), (2,), (3,), (1, 2), (4,)]
    assert saved["article-1"]["article_ids"] == [1, 2]


def test_edition_quotas_apply_to_threshold_and_relative_picks_by_topic():
    from collections import Counter
    rows = []
    for i, topic in enumerate(["News"] * 80 + ["Info"] * 10 + ["Tech"] * 30 + ["Biz"] * 20, 1):
        row = article(i, f"来源{i}", f"机构{i}发布消息", 5 if i <= 90 else 1, entity=f"机构{i}")
        row["digest_signals"]["primary_category"] = topic
        rows.append(row)
    groups = engine.group_events(rows)
    selected = engine.rank_events(groups, [], cutoff=1000, min_events=60,
                                  edition_quotas=engine.digest_quotas({"News":4, "Tech":4, "Biz":2, "Info":0}))
    assert Counter(g["primary_category"] for g in selected) == {"News": 24, "Tech": 24, "Biz": 12}
    assert sum(g.get("selection_basis") == "relative ranking" for g in selected) == 36
    assert sum(not g["reason"] for g in groups) == 60
    assert [g["anchor_id"] for g in selected[:24]] == list(range(1, 25))


def test_custom_quotas_round_and_use_enabled_topics_or_source_fallback():
    quotas = engine.digest_quotas({'Science': 4, 'Info': 3, 'News': 0})
    assert quotas == {'Science': 34, 'Info': 26, 'News': 0}
    assert engine.digest_quotas({'Z': 1, 'A': 1}, 3) == {'Z': 2, 'A': 1}
    rows = [article(i, '日报', f'机构{i}发布消息', 5, entity=str(i)) for i in range(1, 4)]
    rows[0]['digest_signals']['primary_category'] = 'Science'
    rows[1]['digest_signals']['primary_category'] = 'Deleted'
    rows[1]['category'] = 'Info'
    rows[2]['digest_signals']['primary_category'] = 'News'
    selected = engine.rank_events(engine.group_events(rows), [], cutoff=1000, edition_quotas=quotas)
    assert [g['primary_category'] for g in selected] == ['Science', 'Info']


def test_digest_ai_uses_custom_category_keys_and_labels(monkeypatch):
    service = AIService('key', 'https://example.test', 'test')
    service.digest_categories = {'astro': '航天探索'}
    prompts = []

    def chat(messages, **kwargs):
        prompts.append(messages[0]['content'])
        return json.dumps({'summary': '摘要', 'signals': {'primary_category': 'astro'},
                           'items': [{'id': 1, 'event': '卫星升空', 'primary_category': 'astro'}]})

    monkeypatch.setattr(service, 'chat', chat)
    assert service.summarize_with_signals('卫星升空')[1]['primary_category'] == 'astro'
    assert service.batch_digest_signals([{'id': 1, 'title': '卫星升空'}])[1]['primary_category'] == 'astro'
    assert all('astro' in prompt and '航天探索' in prompt and 'News' not in prompt for prompt in prompts)
