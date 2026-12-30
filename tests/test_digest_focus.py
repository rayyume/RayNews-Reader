"""Crowded edition regressions. These are editing fixtures, not news reports."""
from copy import deepcopy
from itertools import combinations
import json
from types import SimpleNamespace

import pytest

from ai_service import AIService
import digest_engine as engine
import digest_review as review
from digest_focus import focus_candidates, roundup_parts, single_story
from podcast_review import review_snapshot
from podcast_script import story_copy


DEFINITIONS = [{"category": "News", "label": "政经新闻"}]


def article(key, title, summary=None, **signals):
    row = dict(id=key, title=title, summary=summary or title, source=f"媒体{key}", category="News",
               ingested_at=2000-key, url=f"/#/article/{key}")
    row["digest_signals"] = engine.normalize_signals(row, dict(
        impact=5, novelty=3, evidence=3, primary_category="News", **signals,
    ))
    return row


def edition(groups):
    selected = engine.rank_events(groups, [], cutoff=3000, min_events=60, edition_quotas={"News": 24})
    engine.prepare_digest_copy(selected, DEFINITIONS)
    engine.finish_digest_copy(selected, {})
    return selected


def members(groups):
    return sorted(sorted(a["id"] for a in g["articles"]) for g in groups)


@pytest.mark.parametrize("title,first,second,values,sentence", [
    ("孟加拉国骚乱及后续进展", "孟加拉国骚乱造成至少17人死亡。", "印度警方逮捕了涉嫌密谋对哈西娜不利的3人。",
     ("17人", "3人"), "孟加拉国骚乱造成至少{0}死亡，另有{1}在印度因涉嫌密谋对哈西娜不利被捕。"),
    ("美国国会公布AI听证会日期", "美国国会在2月9日举行AI听证会。", "美国国会在2027年2月9日举行AI听证会。",
     ("2月9日", "2027年2月9日"), "美国国会在{1}举行AI听证会。"),
    ("银企直联资金被盗", "上海企业损失超1800万元。", "深圳部分企业被盗金额最高达数千万元。",
     ("1800万元", "数千万元"), "上海企业损失超{0}，深圳部分企业被盗金额最高达{1}。"),
], ids=["casualties-and-arrests", "optional-year", "estimated-loss"])
def test_source_values_survive_writing_and_fallback(monkeypatch, title, first, second, values, sentence):
    rows = [article(1, title, first), article(2, title, second)]
    group, = edition(engine.group_events(rows))
    assert group["summary"] == first
    record = engine.event_record(group)
    assert "fact_conflicts" not in record and all("disputed" not in f for f in record["facts"])

    def chat(messages, **kwargs):
        item, = json.loads(messages[1]["content"].splitlines()[0])
        slots = {text: "{" + key + "}" for key, text in item["facts"].items()}
        assert "千万元" not in slots
        body = sentence.format(*(slots[value] for value in values))
        return json.dumps({"items": [{"id": item["id"], "sentence": body}]})

    service = AIService(api_key="unused", endpoint="https://example.test", model="mock")
    monkeypatch.setattr(service, "chat", chat)
    written = service.write_digest_events([group])
    engine.finish_digest_copy([group], written)
    assert sentence.format(*values) in engine.render_digest([group], DEFINITIONS, written)
    engine.finish_digest_copy([group], {1: {"sentence": "已有999人被捕。"}})
    assert group["summary"] == first


@pytest.mark.parametrize("use_signals", [False, True])
def test_topic_tags_alone_cannot_merge_unrelated_security_reports(use_signals):
    tags = "#互联网观察#网络安全"
    rows = [
        article(1, tags, "iVerify于12月29日发布了对iPhone窃密程序P7的分析。"),
        article(2, tags, "美国CISA要求在2027年1月1日前修复漏洞。"),
    ]
    if use_signals:
        for row, event in zip(rows, ["iVerify分析窃密程序", "美国CISA发布修复通知"]):
            row["digest_signals"]["event"] = event
    groups = engine.group_events(rows)
    assert members(groups) == [[1], [2]]
    groups, _ = review.review_events(groups, groups, [], lambda pairs, _: [
        {"id": pair["id"], "verdict": "same_progress"} for pair in pairs
    ])
    selected = edition(groups)
    result, _ = review.review_digest_selection(groups, selected, lambda *_: [
        {"ids": [1, 2], "relation": "duplicate"}
    ])
    assert members(result) == [[1], [2]]
    text = engine.render_digest(result, DEFINITIONS, {})
    assert all(row["summary"] in text for row in rows)


def test_shared_topic_tags_still_allow_a_specific_event_match():
    rows = [article(i, "#互联网观察#网络安全", event="iVerify发布P7窃密程序分析") for i in (1, 2)]
    assert members(engine.group_events(rows)) == [[1, 2]]


def bulletin():
    return [
        article(1, "特朗普宣布美军精确打击古巴哈瓦那港", "特朗普称美军已摧毁哈瓦那港军事设施、海军造船厂及古巴进攻性武器。"),
        article(2, "特朗普宣布对古巴发动军事打击", "特朗普称美国对古巴发动军事打击，此前数月美方持续威胁古巴政府。"),
        article(3, "特朗普拒签AI芯片出口管制法案但允许其生效", "白宫表示，总统不会否决这项法案。"),
        article(4, "古巴主席称将避免冲突升级 特朗普称事先通知古方", "古巴主席称美国军机袭击古巴军事设施，一人受伤。特朗普称美方事先通知古方。"),
        article(5, "美军F-35精确打击古巴哈瓦那海军基地", "特朗普称美军对古巴哈瓦那海军基地实施精确打击。古巴总统称袭击致1人受伤。"),
        article(6, "美国打击古巴哈瓦那海军基地仓库", "美国对古巴哈瓦那一处古巴海军基地仓库发动打击，现场浓烟滚滚；同时一场东北风暴威胁年末出行。"),
        article(10, "特朗普称空袭前数小时已通知古巴领导层", "特朗普称美军空袭古巴哈瓦那前数小时已通知古巴领导层，宣布摧毁哈瓦那港军事设施。"),
        article(13, "美国MATCH法案将生效，芯片管制延伸至设备", "新规的适用范围包括芯片制造设备。"),
        article(15, "特朗普警告芯片出口管制法案或迫使中国对台动武", "特朗普称，相关限制可能加剧台海紧张局势。"),
        article(18, "特朗普称美军打击古巴，Megaspeed因涉嫌非法转移芯片被起诉",
                "特朗普称美军对古巴发动军事打击，摧毁其无人机与导弹项目；Megaspeed因涉嫌非法转移芯片被起诉。"),
        article(22, "特朗普宣布对古巴军事打击", "美国总统特朗普宣布对古巴发动军事打击，报道同时回顾冷战以来美国在拉丁美洲的多次军事干预。"),
        article(24, "学生贷款还款新规令九名借款人月供大涨", "特朗普政府7月1日生效的学生贷款还款新规导致九名借款人月供大幅上涨。"),
    ]


def test_crowded_edition_recovers_missing_angles_without_a_roundup_bridge():
    rows = bulletin()
    original = deepcopy(rows)
    groups = [engine.group_events([row])[0] for row in rows]
    selected = edition(groups)
    reviewed = []

    def decide(payload, timeout):
        reviewed.extend(payload)
        assert payload[0]["focus_id"] == payload[0]["id"]
        return [{"ids": [row["id"] for row in payload], "relation": "complementary"}]

    result, stats = review.review_digest_selection(groups, selected, decide, scope="focus")
    assert {row["id"] for row in reviewed} == {1, 2, 4, 5, 6, 10, 22}
    assert all("风暴" not in row["copy"] for row in reviewed)
    assert stats["refocused"] == 1 and stats["merges"] == 6
    assert members(result) == [[1, 2, 4, 5, 6, 10, 22], [3], [13], [15], [18], [24]]
    published = edition(result)
    lead = engine.event_record(published[0])
    assert lead["publisher_count"] == 7
    assert lead["review"]["editorial"][0]["lead_id"] == reviewed[0]["id"]
    prosecution = engine.event_record(next(g for g in published if g["representative"]["id"] == 18))
    assert prosecution["article_ids"] == [18] and prosecution["sources"][0]["article_id"] == 18
    assert prosecution["headline"] == prosecution["event"] == "Megaspeed因涉嫌非法转移芯片被起诉"
    assert "古巴" not in prosecution["summary"]
    rendered = engine.render_digest(published, DEFINITIONS, {})
    assert "Megaspeed" not in rendered and rendered.count("美国MATCH法案") == 1
    assert rows == original


def test_missing_pairs_are_asked_not_inferred_and_share_the_budget(monkeypatch):
    rows = [article(i, f"星港海事通报{chr(65+i)}") for i in range(1, 5)]
    initial = list(combinations(range(4), 2))[:-1]
    monkeypatch.setattr(review, "candidate_pairs",
                        lambda *_: (initial.copy(), [{"id": i} for i in range(1, 6)]))

    def run(*, calls=2, pairs=6, last="same_progress"):
        groups = [engine.group_events([row])[0] for row in rows]
        requested = []

        def compare(items, _):
            requested.append([p["id"] for p in items])
            if items[0]["id"] == 6:
                assert items[0]["left"]["title"] == rows[2]["title"]
                assert items[0]["right"]["title"] == rows[3]["title"]
                return [{"id": 6, "verdict": last}]
            return [{"id": p["id"], "verdict": "complementary"} for p in items]

        result, stats = review.review_events(groups, groups, [], compare, review.ReviewBudget(calls=calls, pairs=pairs))
        assert stats["requests"] <= calls and stats["submitted_pairs"] <= pairs
        return members(result), stats, requested

    combined, stats, asked = run()
    assert combined == [[1, 2, 3, 4]] and asked == [[1, 2, 3, 4, 5], [6]]
    assert stats["cross_checks"] == 1 and stats["reviewed_pairs"] == 6
    for options in ({"pairs": 5}, {"calls": 1}, {"last": "different_progress"}, {"last": "invalid"}):
        result, stats, _ = run(**options)
        assert result == [[1, 2, 3], [4]]
        if options.get("last") == "invalid":
            assert stats["state"] == "partial"


def test_a_single_shared_match_or_a_historical_neighbor_never_authorizes_completion():
    groups = [engine.group_events([article(i, f"第{i}条")])[0] for i in (1, 2, 3)]
    ordered = [(0, 1), (0, 2), (1, 3), (2, 3)]
    assert review._cross_checks(groups, ordered, dict.fromkeys(range(1, 5), "same_progress"), 8) == []


def test_editorial_outlier_is_kept_without_losing_an_agreed_group():
    rows = [article(i, title) for i, title in enumerate([
        "星河正式发布第2代设备", "星河第2代设备公布报价", "现场体验星河第2代设备", "星河第3代设备公布报价",
    ], 1)]
    groups = [engine.group_events([row])[0] for row in rows]
    result, stats = review.review_digest_selection(groups, edition(groups), lambda *_: [
        {"ids": [4, 2, 1, 3], "relation": "complementary"},
    ])
    assert members(result) == [[1, 2, 3], [4]]
    assert stats["excluded"] == 1 and stats["merges"] == 2
    assert "article-4" not in result[0]["review"]["editorial"][0]["event_ids"]


def test_roundup_without_confirming_peer_coverage_cannot_swallow_either_story():
    rows = [row for row in bulletin() if row["id"] in (1, 3, 18)]
    groups = engine.group_events(rows)
    selected = edition(groups)
    pairs, _ = review.candidate_pairs(groups, selected, [], review.ReviewBudget())
    assert all(2 not in pair for pair in pairs)
    result, outcome = review.review_digest_selection(groups, selected, lambda *_: [
        {"ids": [1, 18], "relation": "complementary"}
    ])
    assert outcome["refocused"] == 0 and members(result) == [[1], [3], [18]]
    assert "古巴" in selected[-1]["headline"] and "Megaspeed" in selected[-1]["summary"]
    assert roundup_parts(dict(title="星港机场发生大火，机场消防部门通报起火原因",
                              summary="星港机场发生大火；机场消防部门通报起火原因。")) is None
    copy = "星港公司发布首款云端软件；同时该公司宣布新增研发岗位。"
    assert single_story("星港公司发布首款云端软件", copy) == copy


def test_daily_review_of_retained_excerpt_preserves_the_full_cross_section_report():
    rows = bulletin()
    tech = article(25, "新加坡指控Megaspeed非法转移英伟达芯片",
                   "新加坡警方指控Megaspeed涉嫌购买并转移含英伟达芯片的服务器。")
    tech["category"] = tech["digest_signals"]["primary_category"] = "Tech"
    groups = [engine.group_events([row])[0] for row in [*rows, tech]]
    selected = engine.rank_events(groups, [], cutoff=3000, min_events=60, edition_quotas={"News": 24, "Tech": 1})
    definitions = [*DEFINITIONS, {"category": "Tech", "label": "科技"}]
    engine.prepare_digest_copy(selected, definitions)
    engine.finish_digest_copy(selected, {})

    def decide(events, timeout):
        excerpt, = [e for e in events if e["id"] == 18]
        assert "古巴" not in str(excerpt) and "Megaspeed" in excerpt["headline"]
        return [{"ids": [18, 25], "relation": "complementary"}]

    groups, stats = review.review_digest_selection(groups, selected, decide)
    assert stats["refocused"] == stats["merges"] == 1
    selected = engine.rank_events(groups, [], cutoff=3000, min_events=60, edition_quotas={"News": 24, "Tech": 1})
    engine.prepare_digest_copy(selected, definitions)
    engine.finish_digest_copy(selected, {})
    case, = [engine.event_record(g) for g in selected if "Megaspeed" in g["headline"]]
    assert case["article_ids"] == [18, 25] and case["primary_category"] == "Tech"
    assert case["representative_article_id"] == 25 and case["summary"] == tech["summary"]
    assert len(case["sources"]) == 2 and case["review"]["editorial"][0]["roundups"]
    assert "古巴" not in case["event"] and "古巴" in rows[9]["title"]


@pytest.mark.parametrize("response", [
    {"merge": [1, 2], "keep": [2, 3]}, {"merge": [True], "keep": [2, 3]},
    {"merge": [1, 2], "keep": []}, {"merge": [1, 2, 4], "keep": []}, {"merge": "1,2,3", "keep": []},
])
def test_focused_api_requires_a_disjoint_complete_assignment(monkeypatch, response):
    service = AIService("test", "https://example.test", "test")
    monkeypatch.setattr(service, "chat", lambda *_a, **_k: json.dumps(response))
    payload = [{"id": key, "focus_id": 998, "headline": "标题", "copy": "摘要"} for key in (998, 66, 812, 302)]
    with pytest.raises(ValueError):
        service.review_digest_selection(payload)
    monkeypatch.setattr(service, "chat", lambda *_a, **_k: '{"merge":[3,1],"keep":[2]}')
    assert service.review_digest_selection(payload)[0]["ids"] == [998, 302, 66]


def test_topic_words_and_unsupported_ai_claims_cannot_join_unrelated_stories():
    rows = [
        article(7, "塞尔维亚选举委员会确认萨伊契奇当选总统"),
        article(14, "哈西娜赴印孟边境试图回国，冲突致1死20余伤"),
        article(9, "刚果（金）埃博拉确诊病例超过1.4万例"),
        article(19, "霍尔木兹海峡角力胶着，冲突外溢至东地中海"),
        article(12, "全国人大常委会开始审议首部综合性人工智能法律草案"),
        article(24, "学生贷款还款新规令九名借款人月供大涨"),
        article(3, "特朗普拒签AI芯片出口管制法案但允许其生效"),
        article(13, "美国MATCH法案将生效，芯片管制延伸至设备"),
    ]
    groups = engine.group_events(rows)
    result, stage = review.review_events(groups, groups, [], lambda pairs, _: [
        {"id": pair["id"], "verdict": "same_progress"} for pair in pairs
    ])
    assert stage["unsupported_pairs"] and len(result) == len(rows)
    result, stats = review.review_digest_selection(result, edition(result), lambda *_: [
        {"ids": [a["id"], b["id"]], "relation": "complementary"} for a, b in zip(rows[::2], rows[1::2])
    ])
    assert stats["rejected"] == 4 and len(result) == len(rows)


def _legacy(rows):
    groups = edition([engine.group_events([row])[0] for row in rows])
    records = [engine.event_record({**group, "position": pos}) for pos, group in enumerate(groups, 1)]
    ids = [row["event_id"] for row in records]
    return dict(events=records, event_ids=ids, visible_event_ids=ids.copy(), editorial_review=[{"state": "complete"}])


@pytest.mark.parametrize("cross_section", [False, True])
def test_private_podcast_review_keeps_the_unrelated_story_once(cross_section):
    rows = bulletin()
    if cross_section:
        rows.append(article(25, "新加坡指控Megaspeed非法转移英伟达芯片",
                            "新加坡警方指控Megaspeed涉嫌购买并转移含英伟达芯片的服务器。"))
    snapshot = _legacy(rows)
    snapshot["events"][0]["fact_conflicts"] = [{"kind": "date"}]
    if cross_section:
        snapshot["events"][-1]["primary_category"] = "Tech"
    original = deepcopy(snapshot)
    calls = []

    def decide(payload):
        calls.append(payload)
        if "focus_id" in payload[0]:
            assert len(payload) == 7 and all("风暴" not in e["copy"] for e in payload)
            return [{"ids": [e["id"] for e in payload], "relation": "complementary"}]
        cases = [e for e in payload if "Megaspeed" in e["headline"]]
        assert all("古巴" not in e["copy"] for e in cases)
        if cross_section:
            assert len(cases) == 2
            return [{"ids": [e["id"] for e in cases], "relation": "complementary"}]
        return []

    result, audit = review_snapshot(snapshot, lambda: SimpleNamespace(review_digest_selection=decide))
    assert snapshot == original and audit["state"] == "complete" and len(calls) <= 2
    assert audit["refocused"] == ["article-18"] and audit["merges"] == 6 + cross_section
    assert len(result["events"]) == 6 and result["visible_event_ids"] == result["event_ids"]
    lead, = [e for e in result["events"] if "古巴" in e["headline"]]
    assert len(lead["sources"]) == 7 and len(lead["supplements"]) == 6
    text, method = story_copy(lead, {}, set())
    assert method == "source" and len(text) <= 240 and "风暴" not in str(lead["supplements"])
    assert text == story_copy(lead, {}, {lead["event_id"]})[0]
    case, = [e for e in result["events"] if "Megaspeed" in e["headline"]]
    assert "古巴" not in case["summary"] and "古巴" not in case["event"]
    if cross_section:
        assert case["primary_category"] == "Tech" and case["merged_event_ids"] == ["article-18"]
        assert len(case["sources"]) == 2 and "服务器" in story_copy(case, {}, set())[0]
    else:
        assert case["event_id"] == "article-18" and not case["event_time"]


def test_private_podcast_review_skips_completed_focus_and_invalid_or_conflicting_decisions():
    data = _legacy(bulletin())
    calls = []

    def compare(payload):
        calls.append(payload)
        if "focus_id" in payload[0]:
            return [{"ids": [e["id"] for e in payload], "relation": "complementary"}]
        return []

    service = SimpleNamespace(review_digest_selection=compare)
    data["events"][0]["event_time"] = "2026-12-27"
    data["events"][1]["event_time"] = "2026-12-28"
    result, audit = review_snapshot(data, lambda: service)
    assert result is data and audit["rejection_reasons"] == {"different_time": 1}
    assert "refocused" not in audit
    calls.clear()
    data["editorial_review"].insert(0, {"scope": "focus", "state": "complete"})
    assert review_snapshot(data, lambda: service)[0] is data
    assert len(calls) <= 1 and all("focus_id" not in r for call in calls for r in call)
    data = _legacy(bulletin())
    for invalid in ([{"ids": [1, 2], "relation": "duplicate"}] * 2, None):
        service.review_digest_selection = lambda payload: invalid
        assert review_snapshot(data, lambda: service)[0] is data


@pytest.mark.parametrize("legacy", [False, True])
def test_podcast_keeps_the_attributed_reply_when_model_repeats_only_the_lead(legacy):
    opening = "星港集团宣布下月迁走北岸物流中心，部分线路将重新规划。"
    response = "北岸市交通局回应称，物流中心周边公交站点和现有班次保持不变。"
    event = {"event_id": "e", "headline": "星港集团宣布迁走北岸物流中心", "summary": opening}
    if legacy:
        event["fallback_summary"] = opening + response
        event["fact_conflicts"] = [{"kind": "number"}]
    else:
        event.update(summary=opening + response,
                     review={"editorial": [{"scope": "focus", "relation": "complementary"}]})
    assert story_copy(event, {"e": opening}, set()) == (opening + response, "source")
    concise = "集团将重新规划线路，交通局称公交班次保持不变。"
    assert story_copy(event, {"e": concise}, set()) == (concise, "strict")
    # Do not append a second topic, or force an ordinary story back to full length.
    field = "fallback_summary" if legacy else "summary"
    event[field] = opening + "音乐节组委会宣布下周举办开幕式。"
    assert story_copy(event, {"e": opening}, set()) == (opening, "strict")
    plain = {"event_id": "e", "summary": opening + response, "headline": event["headline"]}
    assert story_copy(plain, {"e": opening}, set()) == (opening, "strict")


def test_ordinary_podcast_group_does_not_read_all_three_accounts_on_script_failure():
    data = _legacy([a for a in bulletin() if a["id"] in {1, 5, 10}])
    data["editorial_review"] = []
    result, audit = review_snapshot(data, lambda: SimpleNamespace(
        review_digest_selection=lambda payload: [{"ids": [1, 2, 3], "relation": "complementary"}]))
    assert audit["merges"] == 2
    lead, = result["events"]
    copy, _ = story_copy(lead, {}, set())
    assert lead["summary"] in copy and len(lead["supplements"]) == 2
    assert sum(extra["summary"] in copy for extra in lead["supplements"]) <= 1
    assert story_copy(lead, {lead["event_id"]: "相关部门介绍了现场情况。"}, set())[0] == "相关部门介绍了现场情况。"


@pytest.mark.parametrize("a,b", [
    (article(4, "古巴主席称将避免冲突升级 特朗普称事先通知古方", "袭击造成基础设施受损、一人受伤，古方将避免冲突升级。"),
     article(14, "哈西娜赴印孟边境试图回国，冲突致1死20余伤", "边境冲突造成至少1人死亡、20多人受伤。")),
    (article(9, "刚果（金）埃博拉确诊病例超过1.4万例", "其中7066人死亡，波及多个省份。"),
     article(16, "俄罗斯袭击乌克兰六地区致12人死亡，欧洲多国报告无人机事件", "造成12人死亡。")),
    (article(5, "美军F-35精确打击古巴哈瓦那海军基地", "无人机和导弹项目相关设施受损；古巴总统称袭击致1人受伤。"),
     article(16, "俄罗斯袭击乌克兰六地区致12人死亡，欧洲多国报告无人机事件", "乌军使用弹道导弹打击元件工厂。")),
])
def test_casualty_phrases_and_weapons_cannot_connect_unrelated_reports(a, b):
    groups = engine.group_events([a, b])
    proposal = {"ids": [a["id"], b["id"]], "relation": "complementary"}
    _, stage = review.review_digest_selection(groups, edition(groups), lambda *_: [proposal])
    assert stage["rejected"] == 1 and stage["merges"] == 0
    data = _legacy([a, b])
    data["editorial_review"] = []
    result, _ = review_snapshot(data, lambda: SimpleNamespace(
        review_digest_selection=lambda _: [dict(proposal, ids=[1, 2])]))
    assert result is data


def test_focus_is_not_triggered_by_a_shared_company_alone():
    name = "星港国际精密制造集团"
    rows = {i: {"headline": name + title, "copy": name + title, "entities": [name]}
            for i, title in enumerate(("上调电池报价", "出售物流子公司", "聘请新任财务总监", "研发中心迁址"))}
    assert focus_candidates(rows) == []


@pytest.mark.parametrize("with_entities,with_actions", [(False, False), (True, False), (True, True)])
def test_shared_subject_and_empty_actions_are_not_evidence_of_a_common_event(with_entities, with_actions):
    name = "星港国际精密制造集团"
    reports = ["上调电池报价", "出售物流子公司", "聘请新任财务总监", "研发中心迁址", "下调电池报价"]
    rows = [article(i, name + title, entities=[name] if with_entities else [], action=title[:2] if with_actions else "")
            for i, title in enumerate(reports, 1)]
    groups = engine.group_events(rows)
    assert members(groups) == [[1], [2], [3], [4], [5]]
    result, _ = review.review_events(groups, groups, [], lambda batch, _: [
        {"id": row["id"], "verdict": "same_progress"} for row in batch
    ])
    assert members(result) == [[1], [2], [3], [4], [5]]
    assert engine.rank_events([groups[-1]], [rows[0]["digest_signals"]], cutoff=3000)
    if with_entities:
        update = article(6, name + "上调电池报价并公布细节", entities=[name])
        assert members(engine.group_events([rows[0], update])) == [[1, 6]]


@pytest.mark.parametrize("with_entities", [False, True])
def test_long_prefix_cannot_bypass_subject_check_in_title_fallback(with_entities):
    name = "星港国际精密制造集团高新技术产业园投资管理有限公司"
    rows = [article(i, name + verb, entities=[name] if with_entities else []) for i, verb in enumerate(("分红", "招聘"), 1)]
    assert members(engine.group_events(rows)) == [[1], [2]]


@pytest.mark.parametrize("support", ["distinct", "syndicated", "same_copy", "one_angle"])
def test_two_distinct_originals_can_cover_both_angles_but_one_roundup_cannot(support):
    heading = "云川机场地铁北线开通首周乘客可凭登机牌免费乘车"
    opening = "云川机场地铁北线今天正式开通。"
    fares = "开通首周乘客凭登机牌免费乘车。"
    second = {"one_angle": opening, "same_copy": opening + fares}.get(support, "据市交通局消息，" + opening + fares)
    rows = [
        article(1, heading, opening + fares),
        article(2, heading if support == "syndicated" else "云川机场地铁北线迎来首班列车", second),
        article(3, "地铁集团介绍云川机场地铁北线运营安排", opening),
        article(4, "旅客体验云川机场地铁北线正式开通", opening),
        article(5, "开通首周乘客凭登机牌免费乘车", fares),
    ]
    lead, other, third, opening_group, fares_group = [engine.group_events([r])[0] for r in rows]
    for group in (other, third):
        engine.merge_reviewed_group(lead, group)
    groups = [lead, opening_group, fares_group]

    def confirm(payload, _):
        assert payload[0]["focus_id"] == 1 and {row["id"] for row in payload} == {1, 4, 5}
        return [{"ids": [1, 4, 5], "relation": "complementary"}]

    result, stage = review.review_digest_selection(groups, edition(groups), confirm, scope="focus")
    assert stage["state"] == "complete"
    if support == "distinct":
        assert members(result) == [[1, 2, 3, 4, 5]]
    else:
        assert members(result) == [[1, 2, 3], [4], [5]] and stage["rejected"] == 1


def test_project_approval_opening_and_closure_do_not_collapse_into_one_event():
    reports = [
        ("青禾港跨海大桥今天正式通车", "市交通局宣布青禾港跨海大桥今天正式通车，往来两岸车程缩短。"),
        ("青禾港跨海大桥迎来第一批旅客", "青禾港跨海大桥今天开通，首批旅客已乘巴士通过。"),
        ("青禾港跨海大桥通车后车程缩短一半", "交通局称青禾港跨海大桥通车，两岸车程可缩短一半。"),
        ("交通局披露青禾港跨海大桥通车首日收费标准", "青禾港跨海大桥正式通车，交通局同时公布收费标准。"),
        ("直击青禾港跨海大桥通车现场", "青禾港跨海大桥今天通车，开通仪式在桥头举行。"),
        ("青禾港跨海大桥今日开放交通", "市交通局宣布，青禾港跨海大桥今晨起正式通车。"),
        ("青禾港跨海大桥二期工程获批", "市政府批准青禾港跨海大桥二期工程的建设方案，年内开始施工。"),
        ("青禾港跨海大桥因台风临时封闭", "青禾港跨海大桥通车后受台风影响，交警决定当天临时封闭大桥。"),
        ("青禾港机场新增国际航线", "青禾港机场新增两条国际航线，这是今年的第二次扩容。"),
        ("青禾港跨海大桥开通，星河药业发起产品召回", "青禾港跨海大桥今天正式通车，迎来首批旅客；星河药业发起产品召回。"),
    ]
    groups = [engine.group_events([article(i, *report)])[0] for i, report in enumerate(reports, 1)]
    result, outcome = review.review_digest_selection(groups, edition(groups), lambda events, _: [
        {"ids": [e["id"] for e in events], "relation": "complementary"}
    ], scope="focus")
    assert outcome["candidates"] == 6
    assert members(result) == [[1, 2, 3, 4, 5, 6], [7], [8], [9], [10]]
    assert result[-1]["headline"] == "星河药业发起产品召回"
    # A later reviewer that groups all three stages cannot override the guard.
    remaining, stats = review.review_digest_selection(result, edition(result), lambda *_: [
        {"ids": [result[0]["representative"]["id"], 7, 8], "relation": "duplicate"}
    ])
    assert remaining == result and stats["rejected"] == 1


def test_detached_bulletin_handling_does_not_strip_an_update_or_a_lone_report():
    title = "北岸新区全面开放滨江公园"
    for extra in ("市民代表表示安全设施还不充足。", "附近车站新增12辆接驳巴士。", "当地警方否认存在重大隐患。"):
        summary = title + "，部分步道仍限行；同时" + extra
        assert single_story(title, summary) == summary
    summary = title + "，部分步道仍限行；与此同时一场强降雨影响南部山区出行。"
    assert edition(engine.group_events([article(1, title, summary)]))[0]["summary"] == summary


def test_two_fragments_of_a_large_story_are_checked_with_a_binary_verdict(monkeypatch):
    rows = [row for row in bulletin() if row["id"] in (1, 2, 5, 6)]
    groups = [engine.group_events([row])[0] for row in rows]
    engine.merge_reviewed_group(groups[0], groups[1])
    engine.merge_reviewed_group(groups[2], groups[3])
    groups = [groups[0], groups[2]]
    selected = edition(groups)
    service = AIService("test", "https://example.test", "test")
    for response, state in (('{"merge":1}', "failed"), ('{"merge":false}', "complete"),
                            ('{"merge":true}', "complete")):
        monkeypatch.setattr(service, "chat", lambda *_a, **_k: response)
        result, stats = review.review_digest_selection(
            groups, selected, lambda payload, _: service.review_digest_selection(payload), scope="focus",
        )
        assert stats["state"] == state and stats["candidates"] == 2
        assert len(result) == (1 if "true" in response else 2)


def test_fallback_uses_an_attributed_account_and_preserves_the_writers_evidence_budget(monkeypatch):
    first = article(1, "星港工厂突发火灾", "星港消防通报，星港工厂突发火灾，消防员已有30人前往救援。")
    rows = [first] + [{**first, "id": i, "summary": f"星港工厂起火，{i}号媒体转述通报。"} for i in range(2, 10)]
    group = engine.group_events(rows)[0]
    supplement = article(20, "星港工厂起火后全员撤离", "园区管委会表示，星港工厂员工共80人已安全撤离，暂无人员伤亡。")
    engine.merge_reviewed_group(group, engine.group_events([supplement])[0])
    edition([group])
    assert group["summary"] == first["summary"] + supplement["summary"]
    service = AIService("test", "https://example.test", "test")
    captured = []

    def chat(messages, **_):
        captured.extend(json.loads(messages[-1]["content"].splitlines()[0]))
        return '{"items":[]}'

    monkeypatch.setattr(service, "chat", chat)
    service.write_digest_events([group])
    assert len(captured[0]["source_evidence"]) == 5
    assert captured[0]["source_evidence"][1]["article_id"] == 20
    written = "星港工厂起火后，园区管委会表示员工已安全撤离。"
    engine.finish_digest_copy([group], {1: {"sentence": written}})
    assert group["summary"] == written


def test_crowded_writer_provides_one_output_slot_per_story_and_keeps_the_response(monkeypatch):
    groups = [engine.group_events([row])[0] for row in bulletin()]
    merged, stats = review.review_digest_selection(groups, edition(groups), lambda payload, _: [
        {"ids": [row["id"] for row in payload], "relation": "complementary"}
    ], scope="focus")
    assert stats["merges"] == 6
    lead, other = edition(merged)[:2]
    service = AIService("test", "https://example.test", "test")
    ids = [group["representative"]["id"] for group in (lead, other)]

    def chat(messages, **_):
        data, schema = messages[-1]["content"].splitlines()
        first, second = json.loads(data)
        assert "source_evidence" not in first and "article_id" not in data
        assert "古巴" in first["summary"] and "受伤" in first["summary"]
        assert first["其他角度"] and "风暴" not in str(first)
        assert [row["id"] for row in json.loads(schema[schema.index("{"):])["items"]] == ids
        return json.dumps({"items": [dict(id=ids[0], sentence="甲"), dict(id=ids[0], sentence="乙"),
                                     dict(id=second["id"], sentence="独立新闻。")]})

    monkeypatch.setattr(service, "chat", chat)
    assert list(service.write_digest_events([lead, other])) == ids[1:]


def test_rendering_headline_as_a_sentence_opening_does_not_drop_any_qualification():
    title = "星河公司宣布建设新工厂"
    detail = "，但尚未确定具体日期。有关方面未予证实。"
    row = article(1, title, title + detail)
    group, = edition(engine.group_events([row]))
    text = engine.render_digest([group], DEFINITIONS, {})
    assert text.count(title) == 1 and f"**{title}**{detail}" in text and "媒体1" in text
    group["summary"] = "星河公司否认建设新工厂。"
    assert "否认建设新工厂" in engine.render_digest([group], DEFINITIONS, {})


@pytest.mark.parametrize("cross_section", [False, True])
def test_generated_snapshot_backfills_the_same_section_and_keeps_every_source(tmp_path, monkeypatch, cross_section):
    import web_server as server

    day = "2026-12-28"
    path = tmp_path / "news.db"
    path.touch()
    rows = bulletin() + [article(i, f"铁路第{i}号线路公布新时刻表", f"第{i}号线路的首班车将提前发车。")
                         for i in range(31, 52)]
    tech = (article(70, "新加坡指控Megaspeed非法转移英伟达芯片", "警方指控Megaspeed涉嫌购买并转移含英伟达芯片的服务器。")
            if cross_section else article(70, "天文台公布深空巡天图像", "图像展示了银河系外围的星团。"))
    tech["category"] = tech["digest_signals"]["primary_category"] = "Tech"
    rows.append(tech)
    monkeypatch.setattr(server, "NEWS_DB", str(path))
    monkeypatch.setattr(server, "_digest_category_definitions", lambda: [
        {"category": "News", "label": "政经新闻", "digest_weight": 40},
        {"category": "Tech", "label": "科技新闻", "digest_weight": 60},
    ])
    monkeypatch.setattr(server, "_fetch_articles_by_date", lambda *_a, **_k: deepcopy(rows))
    monkeypatch.setattr(server, "get_system_ai_config", lambda: {"enabled": True, "api_key": "test"})
    calls, written = [], []

    class Service:
        def compare_digest_pairs(self, pairs):
            return [{"id": p["id"], "verdict": "insufficient_evidence"} for p in pairs]

        def write_digest_events(self, events):
            written.extend(members(events))
            return {}

        def review_digest_selection(self, events):
            keys = [e["id"] for e in events]
            calls.append(keys)
            if "focus_id" in events[0]:
                return [{"ids": keys, "relation": "complementary"}]
            return []

    monkeypatch.setattr(server, "_digest_ai_service", lambda *_: Service())
    result = server._generate_daily_summary_global(day)
    assert result, server._daily_summary_last_error
    snapshot = server._load_finalized_digest(day)
    assert [r["scope"] for r in snapshot["editorial_review"]] == ["focus", "edition"] + ["excerpt"] * cross_section
    assert len(calls) == 2 + cross_section and 18 not in calls[0] and 18 in calls[1]
    assert snapshot["editorial_review"][0]["refocused"] == 1
    assert len(snapshot["events"]) == len(snapshot["event_ids"]) == 25
    assert sum(e["primary_category"] == "News" for e in snapshot["events"]) == 24
    assert sorted(a for row in snapshot["events"] for a in row["article_ids"]) == sorted(
        [row["id"] for row in bulletin() if cross_section or row["id"] != 18] + list(range(31, 50)) + [70]
    )
    assert [1, 2, 4, 5, 6, 10, 22] in written and written.count([70]) == 1
    assert result["stats"]["rule_merges"] == 1
    if cross_section:
        assert calls[-1] == [70, 18]
        case, = [row for row in snapshot["events"] if "Megaspeed" in row["headline"]]
        assert case["article_ids"] == [18, 70] and case["primary_category"] == "Tech"
    else:
        assert "Megaspeed" not in result["summary"]
        assert written.count([49]) == 1
    assert "风暴" not in result["summary"]
    assert server._generate_daily_summary_global(day)["summary"] == result["summary"] and len(calls) == 2 + cross_section


@pytest.mark.parametrize("first,second", [
    (article(1, "林晓明宣布港口扩建", "林晓明宣布启动北岸码头二期工程。", entities=["林晓明"], location="北城"),
     article(2, "林晓明宣布设立奖学金", "林晓明宣布向贫困学生提供资助。", entities=["林晓明"], location="北城")),
    (article(1, "山区巴士坠谷致多人死伤", "驾驶员试图避开巨石，造成至少3人死亡、10人受伤。"),
     article(2, "边境冲突致1死20余伤", "人群试图越境，造成至少1人死亡、20多人受伤。")),
    (article(1, "星河公司计划收购物流企业", "星河公司向银行申请融资。", entities=["星河公司"]),
     article(2, "南岸机场新航站楼启用", "星河公司是首家入驻企业。", entities=["星河公司"])),
    (article(1, "甲国拒签AI芯片出口管制法案但允许其生效", entities=["甲国"], location="甲国"),
     article(2, "甲国海外交易法案将生效，芯片管制延伸至设备", entities=["芯片"], location="甲国")),
])
def test_inferred_locations_attribution_and_casualties_do_not_certify_a_match(first, second):
    groups = [engine.group_events([row])[0] for row in (first, second)]
    result, stage = review.review_digest_selection(groups, edition(groups), lambda *_: [
        {"ids": [1, 2], "relation": "complementary"}
    ])
    assert len(result) == 2 and stage["rejected"] == 1


@pytest.mark.parametrize("planned,actual", [
    ("计划签署", "已签署"), ("拟签署", "已经正式签署"), ("将签署", "正式签署"),
    ("待签署", "签署"), ("预计生效", "已生效"), ("拟实施", "开始实施"),
    ("计划开工", "已开工"), ("即将通车", "正式通车"), ("预计复产", "已复产"),
    ("尚未签署", "已签署"), ("拒绝签署", "已签署"),
])
def test_stage_only_update_survives_grouping_history_and_editorial_review(planned, actual):
    from digest_facts import compatible

    first, second = [
        article(i, "两地公布跨境合作项目最新进展", action="公布", stage=stage)
        for i, stage in enumerate([planned, actual], 1)
    ]
    assert not compatible(first, second) and not compatible(second, first)
    groups = engine.group_events([first, second])
    assert members(groups) == [[1], [2]]
    assert engine.rank_events([groups[1]], [first["digest_signals"]], cutoff=3000)
    result, stats = review.review_digest_selection(groups, edition(groups), lambda *_: [
        {"ids": [1, 2], "relation": "duplicate"}
    ])
    assert members(result) == [[1], [2]] and stats["rejected"] == 1


def test_shared_signature_action_does_not_erase_an_explicit_stage_change():
    from digest_facts import compatible

    rows = [article(i, "双方公布贸易协定进展", action="签署法案", stage=stage)
            for i, stage in enumerate(["计划签署", "已签署"], 1)]
    assert not compatible(*(row["digest_signals"] for row in rows))
    groups = engine.group_events(rows)
    assert members(groups) == [[1], [2]]
    assert review.candidate_pairs(groups, groups, [], review.ReviewBudget())[0] == []


@pytest.mark.parametrize("before,after", [
    ({"action": "计划签署"}, {"stage": "已签署"}),
    ({"action": "拟签署合作协议"}, {"action": "已经签署合作协议"}),
    ({"title": "两国计划签署跨境运输合作协议"}, {"title": "两国已签署跨境运输合作协议"}),
    ({"stage": "预计生效"}, {"action": "新规已生效"}),
    ({"action": "拟实施新规"}, {"title": "两地开始实施新规"}),
    ({"title": "北岸项目即将开工"}, {"action": "项目已开工"}),
    ({"action": "预计投产"}, {"title": "北岸工厂正式投产"}),
    ({"title": "跨江大桥计划通车"}, {"title": "跨江大桥正式通车"}),
    ({"title": "新桥下月正式通车"}, {"title": "新桥已通车"}),
    ({"title": "新桥将于明年三月正式通车"}, {"action": "已通车"}),
])
def test_explicit_progress_without_stage_survives_grouping_history_and_review(before, after):
    # The normalized event can lose the distinction still present in the source title.
    common = "两地跨境合作项目进展"
    first, second = [article(i, event=common, **{"title": common, **data})
                     for i, data in enumerate([before, after], 1)]
    groups = engine.group_events([first, second])
    assert members(groups) == [[1], [2]]
    past = {**engine.event_record(edition([groups[0]])[0]), "digest_date": "2026-12-21"}
    assert engine.rank_events([groups[1]], [past], cutoff=3000)
    assert review.candidate_pairs(groups[1:], groups[1:], [past], review.ReviewBudget())[0] == []
    result, stats = review.review_digest_selection(groups, edition(groups), lambda *_: [
        {"ids": [1, 2], "relation": "duplicate"}
    ])
    assert members(result) == [[1], [2]] and stats["rejected"] == 1


@pytest.mark.parametrize("before,after", [
    ({"action": "计划签署"}, {"action": "签署"}),
    ({"action": "计划签署"}, {"action": "拟正式签署"}),
    ({"action": "已投产"}, {"action": "正式投产"}),
    ({"title": "投资计划获批"}, {"title": "投资计划已获批"}),
    ({"title": "新桥下月正式通车"}, {"action": "预计通车"}),
    ({"stage": "已签署", "action": "计划签署"}, {"stage": "正式签署"}),
    ({"summary": "双方此前计划签署协议"}, {"action": "已签署"}),
    ({"title": "双方原计划签署，现已签署协议"}, {"action": "已签署"}),
])
def test_unclear_or_equivalent_progress_allows_duplicates(before, after):
    common = "双方公布贸易协定进展"
    rows = [article(i, event=common, **{"title": common, **data})
            for i, data in enumerate([before, after], 1)]
    assert members(engine.group_events(rows)) == [[1, 2]]


@pytest.mark.parametrize("first,second", [
    ("拟签署", "计划正式签署"), ("已签署", "正式签署"), ("将通车", "预计通车"),
    ("计划签署", ""), ("已签署", "进展更新"),
])
def test_equivalent_or_uncertain_stage_does_not_block_a_duplicate(first, second):
    rows = [article(i, "双方公布贸易协定进展", action="签署", stage=stage)
            for i, stage in enumerate([first, second], 1)]
    assert members(engine.group_events(rows)) == [[1, 2]]


def test_codes_are_whole_identifiers_and_signed_amounts_remain_numbers():
    from digest_facts import atoms, compatible

    values = atoms("F-35、GPT-4o、CVE-2025-0123，调整幅度-35%。")
    assert [(v[0], v[3]) for v in values] == [
        ("identifier", "F-35"), ("identifier", "GPT-4o"),
        ("identifier", "CVE-2025-0123"), ("number", "-35%"),
    ]
    assert not compatible({"title": "新型F-35完成试飞"}, {"title": "新型F-22完成试飞"})
    assert compatible({"title": "F-35完成试飞"}, {"title": "试飞包含35架飞机"})


def test_a_negated_signature_cannot_turn_into_a_signed_bill_or_immediate_effect():
    from digest_facts import atoms, collect_facts, compatible, render_fact_text

    text = "总统不会签署国会一致通过的出口法案，但允许该法案未经签署生效。"
    assert "signed" not in {value for _, value, *_ in atoms(text)}
    assert not compatible({"title": text}, {"title": "总统已签署国会一致通过的出口法案"})
    assert not compatible({"title": "贸易立法", "stage": "已签署"}, {"title": "贸易立法", "stage": "已生效"})
    facts = collect_facts([article(1, "总统拒签出口法案但允许其生效", text)])
    displays = {fact["display"] for fact in facts}
    assert "拒签" in displays and "签署" not in displays
    assert render_fact_text("该法案将立即生效。", facts) is None
    assert render_fact_text(text, facts) == text


def test_a_valid_headline_bound_cannot_replace_a_different_exact_figure_in_the_copy():
    from digest_facts import render_fact_text

    title = "科技节观众超过1.4万人"
    summary = "组委会介绍，科技节观众达到14001人，其中7066人来自外地。"
    row = article(1, title, summary)
    group, = edition(engine.group_events([row]))
    event = engine.event_record(group)
    keys = {f["display"]: "{" + f["key"] + "}" for f in event["facts"]}
    wrong = "科技节观众达到" + keys["1.4万"] + "人，其中" + keys["7066人"] + "来自外地。"
    # The unit may be part of one slot ('14001人') but not another ('1.4万').
    swapped = "科技节观众达到" + keys["7066人"] + "，其中" + keys["14001人"] + "来自外地。"
    for text in (wrong, swapped):
        assert render_fact_text(text, group["facts"], slot_sources=[summary]) is None
        assert story_copy(event, {event["event_id"]: text}, set()) == (summary, "source")
        engine.finish_digest_copy([group], {1: {"sentence": text}})
        assert group["summary"] == summary
    right = "科技节观众达到" + keys["14001人"] + "，其中" + keys["7066人"] + "来自外地。"
    assert story_copy(event, {event["event_id"]: right}, set()) == (summary.split("，", 1)[1], "strict")


def test_condensing_only_the_lead_does_not_erase_a_verified_response():
    lead = article(1, "星港厂区发生火灾", "消防通报，星港厂区发生火灾，现场已有消防员前往救援。")
    reply = article(2, "园区回应星港厂区火灾", "园区负责人表示，星港厂区员工已全部撤离，暂无人员伤亡。")
    third = article(3, "消防员正在星港厂区救援", "星港厂区发生火灾，消防员正在救援。")
    group = engine.group_events([lead])[0]
    group["lead_id"] = 1
    for row in (reply, third):
        engine.merge_reviewed_group(group, engine.group_events([row])[0])
    edition([group])
    assert group["combined_summary"].endswith(reply["summary"])
    shortened = "星港厂区发生火灾，现场已有消防员前往救援。"
    engine.finish_digest_copy([group], {1: {"sentence": shortened}})
    assert group["summary"] == shortened + reply["summary"]
    event = engine.event_record(group)
    assert story_copy(event, {event["event_id"]: event["headline"]}, set()) == (group["summary"], "source")
    synthesized = "星港厂区发生火灾，园区负责人表示员工已全部撤离。"
    engine.finish_digest_copy([group], {1: {"sentence": synthesized}})
    assert group["summary"] == synthesized
