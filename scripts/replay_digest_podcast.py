#!/usr/bin/env python3
"""Replay the seven digest acceptance days from a read-only RayNews export."""

import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from podcast_jobs import PodcastJobs
from source_categories import local_short_source_name, lookup_source_by_domain


FIRST = date(2026, 12, 16)
DAYS = [(FIRST + timedelta(days=i)).isoformat() for i in range(7)]
TARGET_CATEGORIES = {441622: "Tech", 441691: "Tech", 441817: "News", 437144: "News"}


def _open_readonly(file):
    return sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)


def load_expectations(plan):
    positive, boundary = {}, []
    for line in plan.read_text().splitlines():
        parts = [value.strip() for value in line.strip("|").split("|")]
        if len(parts) != 3:
            continue
        if re.fullmatch(r"12/(?:16|17|18|19|20|21|22)", parts[0]) and re.fullmatch(r"[0-9, ]+", parts[2]):
            day = "2026-12-" + parts[0][-2:]
            positive.setdefault(day, []).append(tuple(map(int, parts[2].split(","))))
        if re.fullmatch(r"\d{6}、\d{6}", parts[1]):
            boundary.append((tuple(map(int, parts[1].split("、"))), "保留" in parts[2], parts[0]))
    if sum(map(len, positive.values())) != 29 or len(boundary) != 6:
        raise ValueError("附件的正例或跨日边界样本列表不完整")
    return positive, boundary


def audit_copy(source, day):
    row = source.execute("SELECT stats FROM daily_summary_global WHERE date=?", (day,)).fetchone()
    if not row:
        raise ValueError(f"数据库缺少 {day} 的已发布基线")
    stats = json.loads(row[0])
    count = stats.get("digest_item_count") or source.execute(
        "SELECT COUNT(*) FROM daily_digest_events WHERE date=? AND selected=1", (day,)
    ).fetchone()[0]
    owner = {}
    for representative, encoded in source.execute(
        "SELECT representative_article_id,event_json FROM daily_digest_events WHERE date=? AND selected=1", (day,)
    ):
        event = json.loads(encoded)
        owner.update({aid: representative for aid in event.get("article_ids", [representative])})
    start, end = stats.get("window_start"), stats.get("window_end")
    if not isinstance(start, int) or not isinstance(end, int):
        raise ValueError(f"数据库缺少 {day} 的原覆盖窗口")
    return count, owner, start, end


def media_keys(source, positive):
    ids = sorted({aid for groups in positive.values() for group in groups for aid in group})
    placeholders = ",".join("?" for _ in ids)
    keys = {}
    for aid, name, domain in source.execute(
        f"SELECT id, COALESCE(NULLIF(group_source,''), source), publisher_domain "
        f"FROM articles WHERE id IN ({placeholders})", ids
    ):
        known = lookup_source_by_domain([domain]) if domain else None
        keys[aid] = local_short_source_name(known[0] if known else name).casefold() or str(aid)
    if set(ids) != set(keys):
        raise ValueError("数据库缺少附件正例的原始文章，无法核对跨媒体重复")
    return keys


def group_reduction(ids, owner):
    # Missing or displaced articles remain independent in this metric, so
    # dropping a headline cannot count as deduplication.
    return len(ids) - len({owner.get(aid, f"missing-{aid}") for aid in ids})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("news_db", type=Path)
    parser.add_argument("plan", type=Path, help="含附录 A/B 的原始开发方案")
    parser.add_argument("--ai-config", type=Path, required=True, help="服务端 AI 配置 JSON，勿提交凭据")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--podcast-dir", type=Path, help="仅生成私有节目，保存在指定验收目录")
    parser.add_argument("--tts-config", type=Path, help="本地 TTS 配置 JSON")
    args = parser.parse_args()
    if bool(args.podcast_dir) != bool(args.tts_config):
        parser.error("请一并提供 --podcast-dir 和 --tts-config")
    positive, boundary = load_expectations(args.plan)
    config = {"enabled": True, **json.loads(args.ai_config.read_text())}
    tts = json.loads(args.tts_config.read_text()) if args.tts_config else None
    with TemporaryDirectory(prefix="raynews-630-replay-") as scratch:
        import os
        os.environ["DATA_DIR"] = scratch
        import web_server as server

        target = Path(scratch) / "news.db"
        server.NEWS_DB = str(target)
        with closing(_open_readonly(args.news_db)) as source, closing(sqlite3.connect(target)) as copy:
            baseline = {day: audit_copy(source, day) for day in DAYS}
            publishers = media_keys(source, positive)
            source.backup(copy)
        resolved = {day: (old[2], old[3]) for day, old in baseline.items()}
        original_window = server._digest_window
        server._digest_window = lambda day, config=None: resolved.get(day) or original_window(day, config)
        installed_config = server.get_daily_summary_config
        server.get_daily_summary_config = lambda: {**installed_config(), "timezone": args.timezone}
        server.get_system_ai_config = lambda: config
        server._note_system_ai_success = lambda: None
        server._note_system_ai_failure = lambda *_: None
        replay, all_owners, suppressed = [], {}, set()
        with sqlite3.connect(target) as copy:
            copy.executemany("DELETE FROM daily_summary_global WHERE date=?", [(day,) for day in DAYS])
            copy.executemany("DELETE FROM daily_digest_events WHERE date=?", [(day,) for day in DAYS])
        for day in DAYS:
            result = server._generate_daily_summary_global(day)
            if not result:
                raise RuntimeError(f"{day} 回放失败：{server._daily_summary_last_error}")
            snapshot = server._load_finalized_digest(day)
            if not snapshot:
                raise RuntimeError(f"{day} 回放未生成可读取的结构化快照")
            before, old_owner, _, _ = baseline[day]
            owner = {aid: event["event_id"] for event in snapshot["events"] for aid in event["article_ids"]}
            all_owners.update({aid: (day, key) for aid, key in owner.items()})
            with sqlite3.connect(target) as copy:
                for encoded, reason in copy.execute(
                    "SELECT event_json, reason FROM daily_digest_events WHERE date=?", (day,)
                ):
                    record = json.loads(encoded)
                    if reason == "already covered" and record.get("prior_coverage"):
                        suppressed.update(record["article_ids"])
            known = positive.get(day, [])
            cross_media, cross_media_total, all_reductions, coverage, categories = 0, 0, 0, [], []
            chosen = {event["event_id"]: event for event in snapshot["events"]}
            for ids in known:
                distinct = {}
                for aid in ids:
                    distinct.setdefault(publishers[aid], aid)
                cross_media += group_reduction(list(distinct.values()), owner)
                cross_media_total += len(distinct) - 1
                all_reductions += group_reduction(ids, owner)
                coverage.append({"ids": ids, "publishers": [publishers[aid] for aid in ids],
                                 "baseline_owners": [old_owner.get(aid) for aid in ids],
                                 "replay_owners": [owner.get(aid) for aid in ids],
                                 "chosen_categories": [chosen.get(owner.get(aid), {}).get("primary_category")
                                                       for aid in ids]})
                for aid in ids:
                    if aid in TARGET_CATEGORIES:
                        actual = chosen.get(owner.get(aid), {}).get("primary_category")
                        categories.append({"article_id": aid, "expected": TARGET_CATEGORIES[aid],
                                           "actual": actual, "passed": actual == TARGET_CATEGORIES[aid]})
            replay.append({"date": day, "before_items": before, "after_items": len(snapshot["events"]),
                           "known_cross_media_removed": cross_media, "known_cross_media_total": cross_media_total,
                           "known_all_removed": all_reductions, "known_groups": coverage,
                           "known_primary_categories": categories, "stats": result["stats"], "events": snapshot["events"]})
        if args.podcast_dir:
            for item in replay:
                day = item["date"]
                morning = date.fromisoformat(day) + timedelta(days=1)
                replay_at = datetime.combine(morning, time(7), ZoneInfo(args.timezone)).timestamp()
                jobs = PodcastJobs(args.podcast_dir, lambda: args.timezone, server._load_finalized_digest,
                                   server._podcast_text_service, lambda: tts, clock=lambda: replay_at)
                jobs.enqueue(day)
                jobs.tick()
                episode = jobs.get(day)
                item["podcast"] = {"state": episode["state"], "error": episode["error"],
                                   "duration": episode["draft"].get("audio", {}).get("duration"),
                                   "sections": episode["draft"].get("section_counts"),
                                   "media": str(jobs.media_file(day, episode["draft"]) or "")}
        controls = [
            {"sample": label, "ids": ids, "passed": (ids[0] in all_owners and ids[1] in all_owners
             and all_owners[ids[0]] != all_owners[ids[1]]) if separate else ids[1] in suppressed}
            for ids, separate, label in boundary
        ]
        report = {"days": replay, "boundary_samples": controls,
                  "known_cross_media_removed": sum(item["known_cross_media_removed"] for item in replay),
                  "known_cross_media_total": sum(item["known_cross_media_total"] for item in replay),
                  "reference_cross_media_total": 42,
                  "known_all_removed": sum(item["known_all_removed"] for item in replay)}
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(f"已知跨媒体重复减少 {report['known_cross_media_removed']}/{report['known_cross_media_total']}，"
              f"附件基线 42 条；全部已知冗余减少 {report['known_all_removed']}/46；"
              f"边界样例通过 {sum(item['passed'] for item in controls)}/{len(controls)}")


if __name__ == "__main__":
    main()
