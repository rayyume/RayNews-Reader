"""Review a private copy of a finalized digest before allocating podcast slots."""
from __future__ import annotations

from itertools import combinations
import logging
import re

from digest_facts import compatible, has_chinese, plain
from digest_review import editorial_groups

logger = logging.getLogger(__name__)


def _tokens(event):
    words = re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9]+", event["headline"] + " " + event["summary"])
    return {word.lower() for word in words if word.isascii()} | {
        word[i:i + 2] for word in words if not word.isascii() for i in range(len(word) - 1)
    }


def _consistent(left, right):
    if len(_tokens(left) & _tokens(right)) < 2:
        return False
    if left.get("event_time") and right.get("event_time") and left["event_time"] != right["event_time"]:
        return False
    if not compatible({**left, "title": left["headline"]}, {**right, "title": right["headline"]}):
        return False
    # A previous conflict or contradictory quantities cannot be resolved by
    # simply combining the text. Keep both attributed accounts in that case.
    def amounts(row):
        result = {}
        for fact in row.get("facts", []):
            if fact["kind"] == "number" and fact["unit"]:
                result.setdefault((fact["unit"], fact["status"]), set()).add(fact["value"])
        return result

    a, b = amounts(left), amounts(right)
    return not any(a[key] - b[key] and b[key] - a[key] for key in a.keys() & b.keys())


def _combine(members):
    primary, *others = sorted(members, key=lambda row: (-row["score"], row["position"]))
    sources = []
    facts = []
    seen = set()
    for member in [primary, *others]:
        for source in member.get("sources", []):
            if source not in sources:
                sources.append(source)
        for fact in member.get("facts", []):
            identity = tuple(fact[k] for k in ("kind", "value", "unit", "status"))
            if identity not in seen:
                facts.append({**fact, "key": f"f{len(facts) + 1}"})
                seen.add(identity)
    return {**primary, "facts": facts, "sources": sources,
            "merged_event_ids": [e["event_id"] for e in others],
            "supplements": [{"headline": e["headline"], "summary": e["summary"]} for e in others]}


def _review_snapshot(snapshot, service_factory):
    """Old digests need a full review. Recheck only overlapping evidence on reviewed editions."""
    events = snapshot["events"]
    audit = {"state": "skipped", "rejected": 0, "merges": 0, "groups": [], "candidates": 0}
    candidates = {}
    for index, event in enumerate(events, 1):
        if (event.get("no_chinese_copy") or event.get("fact_conflicts")
                or any(f.get("disputed") for f in event.get("facts", []))):
            continue
        headline = plain(event.get("headline") or event.get("standard_title"))
        summary = plain(event.get("summary"))
        if has_chinese(headline) or has_chinese(summary):
            candidates[index] = {**event, "headline": headline, "summary": summary}
    previous = snapshot.get("editorial_review")
    if (isinstance(previous, list) and previous and isinstance(previous[-1], dict)
            and previous[-1].get("state") == "complete"):
        tokens = {i: _tokens(e) for i, e in candidates.items()}
        suspects = set()
        for i, j in combinations(tokens, 2):
            overlap = len(tokens[i] & tokens[j])
            if overlap >= max(5, .32 * min(len(tokens[i]), len(tokens[j]))):
                suspects.update((i, j))
        candidates = {i: candidates[i] for i in sorted(suspects)}
    audit["candidates"] = len(candidates)
    if len(candidates) < 2:
        return snapshot, audit
    payload = [{"id": i, "headline": row["headline"], "copy": row["summary"],
                "time": row.get("event_time"), "action": row.get("action"), "category": row.get("primary_category")}
               for i, row in candidates.items()]
    try:
        service = service_factory()
        if hasattr(service, "request_timeout"):
            service.request_timeout = min(30, service.request_timeout)
        proposals = service.review_digest_selection(payload)
        if not isinstance(proposals, list):
            raise ValueError("Invalid editorial groups")
    except Exception as exc:
        logger.warning("Podcast optional review unavailable: %s", type(exc).__name__)
        audit["state"] = "failed"
        return snapshot, audit
    audit["state"] = "complete"
    merged, removed = {}, set()
    for proposal, members in editorial_groups(proposals, candidates, audit):
        if (proposal["relation"] == "reaction" or len(members) > 5
                or not all(_consistent(a, b) for a, b in combinations(members, 2))):
            audit["rejected"] += 1
            continue
        row = _combine(members)
        merged[row["event_id"]] = row
        removed.update(row["merged_event_ids"])
        audit["groups"].append({"primary": row["event_id"], "absorbed": row["merged_event_ids"],
                                "relation": proposal["relation"]})
    if not removed:
        return snapshot, audit
    audit["merges"] = len(removed)
    rows = [merged.get(e["event_id"], e) for e in events if e["event_id"] not in removed]
    result = {**snapshot, "events": rows, "event_ids": [e["event_id"] for e in rows]}
    if "visible_event_ids" in snapshot:
        result["visible_event_ids"] = [key for key in snapshot["visible_event_ids"] if key not in removed]
    return result, audit


def review_snapshot(snapshot, service_factory):
    """Review is optional, even if an old record has incomplete fact metadata."""
    try:
        return _review_snapshot(snapshot, service_factory)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Podcast review skipped incompatible snapshot: %s", type(exc).__name__)
        return snapshot, {"state": "incompatible", "merges": 0}
