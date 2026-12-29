"""Bounded semantic review of same-day and historical digest candidates."""

from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, replace
from itertools import combinations
from math import log, sqrt
import os
import time

from digest_engine import SEMANTIC_CANDIDATE_LIMIT, focus_roundups, merge_reviewed_group
from digest_facts import compatible, plain
from digest_focus import (comparison_cues, corroborated_focus, excerpt_pair, focus_candidates,
                          shared_evidence, single_story, tokens)


VERDICTS = {"same_progress", "complementary", "different_progress", "insufficient_evidence"}
_MATCH = {"same_progress", "complementary"}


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
    title = plain(article.get("title") or signal.get("event"), 130)
    standard = plain(article.get("standard_title"), 120)
    return {
        "title": title,
        "original": plain(article.get("original_title"), 130),
        "standard": standard,
        "summary": single_story(standard or title, plain(article.get("summary"), 280)),
        "event": plain(signal.get("event"), 100),
        "entities": signal.get("entities") or [],
        "action": plain(signal.get("action"), 55),
        "object": plain(signal.get("object"), 70),
        "location": plain(signal.get("location"), 45),
        "stage": plain(signal.get("stage"), 35),
    }


def _features(payload):
    result = Counter()
    for key, weight in (("title", 3), ("original", 2), ("standard", 2),
                        ("summary", 1), ("event", 3), ("action", 2), ("entities", 3),
                        ("object", 4), ("location", 1)):
        value = payload[key]
        result.update({token: weight for token in tokens(" ".join(value) if isinstance(value, list) else value)})
    return result


def candidate_pairs(groups, shortlist, history, budget):
    """Search the entire current pool while putting possible selections first."""
    articles = [group["representative"] for group in groups] + history
    payloads = [_payload(group["representative"], group["signal"]) for group in groups]
    payloads.extend(_payload(record, record) for record in history)
    vectors = [_features(item) if not article.get("roundup") else Counter()
               for article, item in zip(articles, payloads)]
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


def _run_batches(pairs, compare, budget, deadline):
    work = deque((pairs[i:i + budget.batch], False) for i in range(0, len(pairs), budget.batch))
    pending, results = {}, {}
    stats = {"requests": 0, "failed_requests": 0, "retries": 0}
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


def _cross_checks(groups, ordered, results, limit):
    """Ask for missing edges of dense matches. A common neighbor is not a verdict."""
    neighbors = defaultdict(set)
    for key, decision in results.items():
        a, b = ordered[key - 1]
        if b < len(groups) and decision in _MATCH:
            neighbors[a].add(b)
            neighbors[b].add(a)
    # Two independent shared matches, never a chain through one roundup.
    known = set(ordered)
    support = Counter(pair for peers in neighbors.values() for pair in combinations(sorted(peers), 2)
                      if pair not in known)
    missing = []
    for (a, b), count in sorted(support.items(), key=lambda item: (-item[1], item[0])):
        if count < 2 or len(missing) >= limit:
            break
        if all(compatible(i, j) for i in groups[a]["articles"] for j in groups[b]["articles"]):
            missing.append((a, b))
    return missing


def review_events(groups, shortlist, history, compare, budget=None):
    budget = budget or ReviewBudget.configured()
    started = time.monotonic()
    deadline = started + budget.seconds
    ordered, submitted = candidate_pairs(groups, shortlist, history, budget)
    results, stats = _run_batches(submitted, compare, budget, deadline) if submitted else (
        {}, {"requests": 0, "failed_requests": 0, "retries": 0, "timed_out_requests": 0}
    )
    current = len(groups)
    cues = {}
    unsupported = set()

    def evidence(index):
        if index not in cues:
            row = (_payload(groups[index]["representative"], groups[index]["signal"]) if index < current
                   else _payload(history[index-current], history[index-current]))
            cues[index] = comparison_cues(row)
        return cues[index]

    def check_votes(votes):
        for key, decision in votes.items():
            a, b = ordered[key - 1]
            if decision in _MATCH and not shared_evidence(evidence(a), evidence(b)):
                unsupported.add(key)
                votes[key] = "insufficient_evidence"

    check_votes(results)
    # Keep historical comparisons and all initial choices. Spend only unused
    # pairs, requests and wall time on one round of targeted cross-checks.
    remaining = replace(budget, calls=budget.calls - stats["requests"])
    room = min(budget.pairs - len(ordered), remaining.calls * budget.batch)
    extra = _cross_checks(groups, ordered, results, room) if room > 0 and time.monotonic() < deadline else []
    stats["cross_checks"] = len(extra)
    if extra:
        items = [{"id": key, "left": _payload(groups[a]["representative"], groups[a]["signal"]),
                  "right": _payload(groups[b]["representative"], groups[b]["signal"]), "cross_day": False}
                 for key, (a, b) in enumerate(extra, len(ordered) + 1)]
        additional, usage = _run_batches(items, compare, remaining, deadline)
        for key, value in usage.items():
            stats[key] += value
        ordered.extend(extra)
        check_votes(additional)
        results.update(additional)
        submitted.extend(items)
    confirmed = set()
    stats.update(candidate_pairs=len(ordered), reviewed_pairs=len(results), submitted_pairs=len(submitted),
                 same_day_merges=0, historical_suppressions=0, blocked_merges=len(unsupported),
                 unsupported_pairs=len(unsupported))
    audit = defaultdict(list)
    hits = defaultdict(list)
    for key, (a, b) in enumerate(ordered, 1):
        decision = results.get(key, "unreviewed")
        peer = groups[b]["event_id"] if b < current else history[b-current]["event_id"]
        entry = {"decision": decision}
        if key in unsupported:
            entry["reason"] = "insufficient_overlap"
        audit[a].append({"peer": peer, **entry})
        if b < current:
            audit[b].append({"peer": groups[a]["event_id"], **entry})
            if decision in _MATCH:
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


def _consistent_members(members, evidence, focus_id=None):
    """Remove clear outliers, leaving ambiguous conflicts out of the merge."""
    conflicts = {i: set() for i in range(len(members))}
    for i, j in combinations(conflicts, 2):
        if not all(compatible(a, b) for a in members[i]["articles"] for b in members[j]["articles"]):
            conflicts[i].add(j)
            conflicts[j].add(i)
    while any(conflicts.values()):
        # An isolated disagreement has no preferred side. Do not let proposal
        # order break ties or turn an ambiguous pair into a transitive merge.
        worst = max(map(len, conflicts.values()))
        remove = {key for key in conflicts if len(conflicts[key]) == worst}
        conflicts = {key: peers - remove for key, peers in conflicts.items() if key not in remove}
    links = {i: set() for i in conflicts}
    for i, j in combinations(links, 2):
        left = evidence[members[i]["representative"]["id"]]
        right = evidence[members[j]["representative"]["id"]]
        if any(shared_evidence(a, b, secondary=bool(x or y))
               for x, a in enumerate(left) for y, b in enumerate(right)):
            links[i].add(j)
            links[j].add(i)
    active = {i for i in links if links[i]}
    # Every retained story needs direct evidence with a common central report.
    # Reject A-B-C chains, even when the reviewer calls B a joint story.
    if len(active) < 2 or not any(active - {i} <= links[i] for i in active):
        return []
    if len(active) > 2 and any(len(links[i]) < 2 for i in active):
        # A confirmed multi-source lead may already contain both common
        # reports. Count their original titles, never an aggregate summary.
        keys = {members[i]["representative"]["id"] for i in active}
        if focus_id not in keys or not corroborated_focus(
            evidence[focus_id], [evidence[key] for key in keys - {focus_id}]
        ):
            return []
    return [members[i] for i in conflicts if i in active]


def review_digest_selection(groups, selected, review, timeout=30, *, scope="edition"):
    """Apply explicit joint decisions, guarded by all member evidence."""
    stats = {"state": "skipped", "merges": 0, "rejected": 0, "refocused": focus_roundups(selected),
             "scope": scope, "excluded": 0}
    by_id = {group["representative"]["id"]: group for group in selected
             if not group["representative"].get("roundup")}
    if len(by_id) < 2:
        return groups, stats
    payload = {
        key: {"id": key, **_payload(group["representative"], group["signal"]),
              "headline": group["headline"], "copy": single_story(group["headline"], group["summary"]),
              "article_count": len(group["articles"])}
        for key, group in by_id.items()
    }
    if scope == "focus":
        for key, group in by_id.items():
            evidence = set(group.get("evidence_ids", [])) - {key}
            if evidence:
                payload[key]["angles"] = list(dict.fromkeys(
                    plain(a.get("standard_title") or a.get("title"), 80)
                    for a in group["articles"] if a["id"] in evidence
                ))[:6]
        keys = focus_candidates(payload)
    elif scope == "excerpt":
        keys = excerpt_pair(payload, {k for k, g in by_id.items() if g["representative"].get("roundup_excerpt")})
    if scope in {"focus", "excerpt"}:
        if not keys:
            return groups, stats
        by_id = {key: by_id[key] for key in keys}
        payload = {key: {**payload[key], "focus_id": keys[0]} for key in keys}
    stats["candidates"] = len(payload)
    try:
        proposals = review(list(payload.values()), timeout)
        if not isinstance(proposals, list):
            raise ValueError("invalid digest groups")
    except Exception:
        stats["state"] = "failed"
        return groups, stats
    stats["state"] = "complete"
    absorbed = set()
    # Compare individual sources, never a bag of words stitched together
    # across an entire group. The representative alone can omit a key detail.
    evidence = {}
    for key, row in payload.items():
        evidence[key] = [comparison_cues(row)]
        angle_ids = set(by_id[key].get("evidence_ids", [])) - {key}
        for article in by_id[key]["articles"]:
            if article["id"] in angle_ids:
                evidence[key].append(comparison_cues(_payload(article, article["digest_signals"])))
    for proposal, members in editorial_groups(proposals, by_id, stats):
        members = _consistent_members(members, evidence, keys[0] if scope == "focus" else None)
        if len(members) < 2 or (scope in {"focus", "excerpt"} and not any(g is by_id[keys[0]] for g in members)):
            stats["rejected"] += 1
            continue
        stats["excluded"] += len(proposal["ids"]) - len(members)
        primary, *others = sorted(members, key=lambda group: group["anchor_id"])
        audit = {"relation": proposal["relation"], "reason": plain(proposal.get("reason"), 150),
                 "event_ids": [group["event_id"] for group in members], "scope": stats["scope"]}
        if scope in {"focus", "excerpt"}:
            primary["lead_id"] = keys[0]
            audit["lead_id"] = keys[0]
        records = [group.get("review", {}) for group in members]
        primary["review"] = {
            "rule_merges": sum(row.get("rule_merges", 0) for row in records),
            "semantic_merges": sum(row.get("semantic_merges", 0) for row in records) + len(others),
            "pairs": [pair for row in records for pair in row.get("pairs", [])],
            "editorial": [entry for row in records for entry in row.get("editorial", [])] + [audit],
        }
        if excerpts := [row["roundup"] for row in records if row.get("roundup")]:
            audit["roundups"] = excerpts
        for other in others:
            merge_reviewed_group(primary, other)
            absorbed.add(id(other))
        stats["merges"] += len(others)
    return [group for group in groups if id(group) not in absorbed], stats
