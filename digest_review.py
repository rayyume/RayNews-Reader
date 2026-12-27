"""Bounded semantic review of same-day and historical digest candidates."""

from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass
from math import log, sqrt
import os
import re
import time

from digest_engine import SEMANTIC_CANDIDATE_LIMIT, merge_reviewed_group
from digest_facts import compatible, plain


VERDICTS = {"same_progress", "complementary", "different_progress", "insufficient_evidence"}


def _setting(name, default, minimum, maximum):
    try:
        return max(minimum, min(maximum, int(os.getenv("DIGEST_REVIEW_" + name, default))))
    except ValueError:
        return default


@dataclass(frozen=True)
class ReviewBudget:
    neighbors: int = 5
    pairs: int = 240
    batch: int = 12
    calls: int = 24
    workers: int = 2
    request_seconds: int = 25
    seconds: int = 150

    @classmethod
    def configured(cls):
        return cls(_setting("NEIGHBORS", 5, 1, 15), _setting("PAIRS", 240, 1, 500),
                   _setting("BATCH", 12, 1, 25), _setting("CALLS", 24, 1, 50),
                   _setting("WORKERS", 2, 1, 6), _setting("REQUEST_SECONDS", 25, 5, 120),
                   _setting("SECONDS", 150, 5, 360))


def verdicts(raw, expected):
    """Keep valid decisions even when another row is missing or malformed."""
    found, invalid = {}, set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or type(item.get("id")) is not int:
            continue
        key, result = item["id"], item.get("verdict")
        if key not in expected:
            continue
        if not isinstance(result, str) or result not in VERDICTS or (key in found and found[key] != result):
            invalid.add(key)
        else:
            found[key] = result
    return {key: value for key, value in found.items() if key not in invalid}


def _payload(article, signal):
    return {
        "title": plain(article.get("title") or signal.get("event"), 130),
        "original": plain(article.get("original_title"), 130),
        "standard": plain(article.get("standard_title"), 120),
        "summary": plain(article.get("summary"), 280),
        "event": plain(signal.get("event"), 100),
        "entities": signal.get("entities") or [],
        "action": plain(signal.get("action"), 55),
        "object": plain(signal.get("object"), 70),
        "location": plain(signal.get("location"), 45),
        "stage": plain(signal.get("stage"), 35),
    }


def _tokens(value):
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[.-][a-z0-9]+)*", value.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            yield from (word[i:i+2] for i in range(len(word) - 1))
        elif len(word) > 1:
            yield word


def _features(payload):
    result = Counter()
    for key, weight in (("title", 3), ("original", 2), ("standard", 2),
                        ("summary", 1), ("event", 3), ("action", 2), ("entities", 3),
                        ("object", 4), ("location", 1)):
        value = payload[key]
        result.update({token: weight for token in _tokens(" ".join(value) if isinstance(value, list) else value)})
    return result


def candidate_pairs(groups, shortlist, history, budget):
    """Search the entire current pool while putting possible selections first."""
    articles = [group["representative"] for group in groups] + history
    payloads = [_payload(group["representative"], group["signal"]) for group in groups]
    payloads.extend(_payload(record, record) for record in history)
    vectors = [_features(item) for item in payloads]
    frequency = Counter(token for row in vectors for token in row)
    weights = {token: 1 + log((len(vectors) + 1) / (count + 1)) for token, count in frequency.items()}
    norm = [sqrt(sum((weight * weights[word]) ** 2 for word, weight in row.items())) or 1 for row in vectors]
    inverted = defaultdict(list)
    for index, row in enumerate(vectors):
        for word, value in row.items():
            inverted[word].append((index, value * weights[word] ** 2 / norm[index]))
    current = len(groups)
    index_by_id = {a["id"]: index for index, a in enumerate(articles[:current])}
    pairs = {}
    for priority, group in enumerate(shortlist[:SEMANTIC_CANDIDATE_LIMIT]):
        index = index_by_id[group["representative"]["id"]]
        scores = Counter()
        for token, weight in vectors[index].items():
            for other, weighted in inverted[token]:
                scores[other] += weight * weighted / norm[index]
        scores.pop(index, None)
        # Relative score and relevance both matter. Historical comparisons
        # get their own neighbor quota, so today's duplicates cannot crowd them out.
        for historical, maximum in ((False, budget.neighbors), (True, min(2, budget.neighbors))):
            neighbors = sorted(
                ((score, other) for other, score in scores.items()
                 if (other >= current) == historical and score >= (0.10 if historical else 0.06)
                 and compatible(articles[index], articles[other])),
                key=lambda item: (-item[0], item[1]),
            )[:maximum]
            for order, (score, other) in enumerate(neighbors):
                pair = (index, other) if historical else tuple(sorted((index, other)))
                rank = (priority // 15 + order, -score, priority, pair)
                pairs[pair] = min(pairs.get(pair, rank), rank)
    ordered = sorted(pairs, key=pairs.__getitem__)
    submitted = [
        {"id": key, "left": payloads[a], "right": payloads[b], "cross_day": b >= current}
        for key, (a, b) in enumerate(ordered[:budget.pairs], 1)
    ]
    return ordered, submitted


def _run_batches(pairs, compare, budget):
    work = deque((pairs[i:i + budget.batch], False) for i in range(0, len(pairs), budget.batch))
    pending, results = {}, {}
    stats = {"requests": 0, "failed_requests": 0, "retries": 0}
    deadline = time.monotonic() + budget.seconds
    pool = ThreadPoolExecutor(max_workers=budget.workers, thread_name_prefix="digest-review")
    try:
        while work or pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            while work and len(pending) < budget.workers and stats["requests"] < budget.calls:
                batch, retried = work.popleft()
                task = pool.submit(compare, batch, min(budget.request_seconds, max(1, int(remaining))))
                pending[task] = batch, retried
                stats["requests"] += 1
                stats["retries"] += int(retried)
            if not pending:
                break
            done, _ = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            for task in done:
                batch, retried = pending.pop(task)
                try:
                    accepted = verdicts(task.result(), {item["id"] for item in batch})
                except Exception:
                    accepted = {}
                results.update(accepted)
                missing = [row for row in batch if row["id"] not in accepted]
                stats["failed_requests"] += bool(missing)
                if missing and not retried:
                    work.appendleft((missing, True))
    finally:
        stats["timed_out_requests"] = len(pending)
        pool.shutdown(wait=False, cancel_futures=True)
    return results, stats


def review_events(groups, shortlist, history, compare, budget=None):
    budget = budget or ReviewBudget.configured()
    started = time.monotonic()
    ordered, submitted = candidate_pairs(groups, shortlist, history, budget)
    results, stats = _run_batches(submitted, compare, budget) if submitted else (
        {}, {"requests": 0, "failed_requests": 0, "retries": 0, "timed_out_requests": 0}
    )
    current = len(groups)
    confirmed = set()
    stats.update(candidate_pairs=len(ordered), reviewed_pairs=len(results), submitted_pairs=len(submitted),
                 same_day_merges=0, historical_suppressions=0, blocked_merges=0)
    audit = defaultdict(list)
    hits = defaultdict(list)
    for key, (a, b) in enumerate(ordered, 1):
        decision = results.get(key, "unreviewed")
        peer = groups[b]["event_id"] if b < current else history[b-current]["event_id"]
        audit[a].append({"peer": peer, "decision": decision})
        if b < current:
            audit[b].append({"peer": groups[a]["event_id"], "decision": decision})
            if decision in {"same_progress", "complementary"}:
                confirmed.add((a, b))
        elif decision == "same_progress":
            hits[a].append(history[b-current])

    owners = list(range(current))
    members = {index: {index} for index in range(current)}
    for a, b in sorted(confirmed, key=lambda p: (p[0], p[1])):
        left, right = owners[a], owners[b]
        if left == right:
            continue
        # Require all cross-group confirmations, so a single roundup cannot
        # connect two independent otherwise unresolved events.
        if not all(tuple(sorted((x, y))) in confirmed
                   and all(compatible(i, j) for i in groups[x]["articles"] for j in groups[y]["articles"])
                   for x in members[left] for y in members[right]):
            stats["blocked_merges"] += 1
            continue
        members[left].update(members.pop(right))
        for index in members[left]:
            owners[index] = left
        stats["same_day_merges"] += 1

    reviewed = []
    for primary, merged in members.items():
        group = groups[primary]
        for index in sorted(merged - {primary}):
            merge_reviewed_group(group, groups[index])
        records = [entry for index in sorted(merged) for entry in audit[index]]
        group["review"] = {"rule_merges": len(group["articles"]) - len(merged),
                           "semantic_merges": len(merged) - 1, "pairs": records}
        matches = [old for index in sorted(merged) for old in hits[index]]
        if matches:
            old = max(matches, key=lambda item: item["digest_date"])
            # The reviewer has compared the previous and current specific
            # advances. Preserve the link even when newer evidence blocks suppression.
            if all(compatible(article, old) for article in group["articles"]):
                group["prior_coverage"] = {"digest_date": old["digest_date"], "event_id": old["event_id"],
                                           "representative_article_id": old["representative_article_id"]}
                stats["historical_suppressions"] += 1
        reviewed.append(group)
    stats["state"] = ("complete" if len(results) == len(ordered) else
                      "partial" if results else "rules_only")
    stats["elapsed_ms"] = round(1000 * (time.monotonic() - started))
    return reviewed, stats


def editorial_groups(proposals, by_id, stats):
    """Reject invalid or overlapping AI groups before resolving their evidence."""
    assignments = Counter(key for proposal in proposals if isinstance(proposal, dict)
                          and isinstance(proposal.get("ids"), list)
                          for key in proposal["ids"] if type(key) is int)
    for proposal in proposals:
        ids = proposal.get("ids") if isinstance(proposal, dict) else None
        if (not isinstance(ids, list) or len(ids) < 2
                or any(type(key) is not int or key not in by_id or assignments[key] != 1 for key in ids)
                or proposal.get("relation") not in ("duplicate", "complementary", "reaction")):
            stats["rejected"] += 1
            continue
        yield proposal, [by_id[key] for key in ids]


def review_digest_selection(groups, selected, review, timeout=30):
    """Apply explicit joint decisions, guarded by all member evidence."""
    by_id = {group["representative"]["id"]: group for group in selected}
    stats = {"state": "skipped", "merges": 0, "rejected": 0}
    if len(by_id) < 2:
        return groups, stats
    payload = [
        {"id": key, **_payload(group["representative"], group["signal"]),
         "headline": group["headline"], "copy": group["summary"],
         "article_count": len(group["articles"])}
        for key, group in by_id.items()
    ]
    try:
        proposals = review(payload, timeout)
        if not isinstance(proposals, list):
            raise ValueError("invalid digest groups")
    except Exception:
        stats["state"] = "failed"
        return groups, stats
    stats["state"] = "complete"
    absorbed = set()
    for proposal, members in editorial_groups(proposals, by_id, stats):
        if not all(compatible(a, b) for i, group in enumerate(members) for other in members[i + 1:]
                   for a in group["articles"] for b in other["articles"]):
            stats["rejected"] += 1
            continue
        primary, *others = sorted(members, key=lambda group: group["anchor_id"])
        audit = {"relation": proposal["relation"], "reason": plain(proposal.get("reason"), 150),
                 "event_ids": [group["event_id"] for group in members]}
        records = [group.get("review", {}) for group in members]
        primary["review"] = {
            "rule_merges": sum(row.get("rule_merges", 0) for row in records),
            "semantic_merges": sum(row.get("semantic_merges", 0) for row in records) + len(others),
            "pairs": [pair for row in records for pair in row.get("pairs", [])],
            "editorial": [entry for row in records for entry in row.get("editorial", [])] + [audit],
        }
        for other in others:
            merge_reviewed_group(primary, other)
            absorbed.add(id(other))
        stats["merges"] += len(others)
    return [group for group in groups if id(group) not in absorbed], stats
