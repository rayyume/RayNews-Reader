"""Review a private copy of a finalized digest before allocating podcast slots."""
from __future__ import annotations

from itertools import combinations
import logging
import re

from digest_facts import atoms, compatible, has_chinese, plain
from digest_focus import (comparison_cues, covered_lead, focus_candidates, roundup_parts,
                          shared_evidence, single_story, supplement_summary)
from digest_review import editorial_groups

logger = logging.getLogger(__name__)


def _tokens(event):
    words = re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9]+", event["headline"] + " " + event["summary"])
    return {word.lower() for word in words if word.isascii()} | {
        word[i:i + 2] for word in words if not word.isascii() for i in range(len(word) - 1)
    }


def _anchors(row):
    """Extra retrieval cues for paraphrases, never sufficient to authorize a merge."""
    text = row["headline"] + " " + row["summary"]
    amounts = set(re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?:人|名|家|架|吨|公里|亿元|%)", text))
    phrases = {word[i:i+4] for word in re.findall(r"[\u3400-\u9fff]{4,}", text)
               for i in range(len(word) - 3)}
    return amounts, phrases


_CASUALTY = re.compile(r"(?P<bound>超过|逾|超)?(?P<count>\d{1,9}|[一二两三四五六七八九十百千万]+)人"
                       r"(?P<outcome>受伤|死亡|遇难|失踪|获救)")


def _resolve_bounds(members):
    """Keep the original copy, but don't offer a lower bound as an exact fact."""
    if len(members) != 2:
        return members
    reports = []
    for row in members:
        text = row["headline"] + "。" + row["summary"]
        if re.search(r"不超过|未超过|不超|不足|少于|不到|至多|不满|至少|约|近\d|\d[,，.]\d", text):
            return members
        reports.append({m[0]: m for m in _CASUALTY.finditer(text)})
    common = reports[0].keys() & reports[1].keys()
    counts = []
    for report in reports:
        unique = report.keys() - common
        if len(unique) != 1:
            return members
        match = report[next(iter(unique))]
        value = atoms(match["count"] + "人")[0][1]
        counts.append((match, value))
    if not any(match["bound"] for match, _ in counts):
        return members
    (lower, minimum), (exact, value) = sorted(counts, key=lambda pair: not pair[0]["bound"])
    if exact["bound"] or lower["outcome"] != exact["outcome"] or int(value) <= int(minimum):
        return []
    result = []
    for row, (match, number) in zip(members, counts):
        if not match["bound"]:
            result.append(row)
            continue
        rest = (row["headline"] + "。" + row["summary"]).replace(match[0], "")
        if any(v == number and u == "人" for _, v, u, _, _ in atoms(rest)):
            return []
        facts = [f for f in row.get("facts", []) if not (
            f["kind"] == "number" and f["unit"] == "人" and f["value"] == number and f["status"] == "reported")]
        result.append({**row, "facts": facts, "_comparison_title": row["headline"].replace(match[0], "")})
    return result


def _conflict(left, right, *, focused=False):
    # Focus candidates have already matched the lead and another report
    # directly. Only a broad edition pass needs a lexical check on every pair.
    if not focused:
        a, b = (comparison_cues({**row, "title": row["headline"]}) for row in (left, right))
        if not shared_evidence(a, b):
            amounts, phrases = _anchors(left)
            other_amounts, other_phrases = _anchors(right)
            if not (amounts & other_amounts and phrases & other_phrases):
                return "insufficient_overlap"
    if left.get("event_time") and right.get("event_time") and left["event_time"] != right["event_time"]:
        return "different_time"
    if not compatible(*({**row, "title": row.get("_comparison_title", row["headline"])} for row in (left, right))):
        return "incompatible_facts"
    # A previous conflict or contradictory quantities cannot be resolved by
    # simply combining the text. Keep both attributed accounts in that case.
    def amounts(row):
        result = {}
        for fact in row.get("facts", []):
            if fact["kind"] == "number" and fact["unit"]:
                result.setdefault((fact["unit"], fact["status"]), set()).add(fact["value"])
        return result

    a, b = amounts(left), amounts(right)
    if any(a[key] - b[key] and b[key] - a[key] for key in a.keys() & b.keys()):
        return "conflicting_amounts"
    return None


def _combine(members, lead=None):
    primary, *others = sorted(members, key=lambda row: (
        row["event_id"] != lead, -row["score"], row["position"],
    ))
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
    result = {**primary, "facts": facts, "sources": sources,
              "merged_event_ids": [e["event_id"] for e in others],
              "supplements": [{"headline": e["headline"], "summary": e["summary"]} for e in others]}
    if lead or len(members) >= 3:
        # All sources remain available to the editor. Reading every supplement
        # back to back on a missing script would repeat the story on air.
        result["fallback_summary"] = supplement_summary(
            primary["summary"] or primary["headline"], ((row["summary"], False) for row in others)
        )
    return result


def _focus_legacy(candidates, previous):
    """Earlier digests predate focused review. Keep their stored edition immutable."""
    reviewed = isinstance(previous, list) and any(
        isinstance(r, dict) and r.get("scope") == "focus" and r.get("state") == "complete" for r in previous
    )
    rows, bulletins = {}, {}
    for key, row in candidates.items():
        title, summary = row["headline"], row["summary"]
        if parts := roundup_parts({"title": title, "summary": summary}):
            bulletins[key] = parts
            continue
        rows[key] = {**row, "title": title, "copy": single_story(title, summary),
                     "article_count": len(row.get("article_ids") or [key])}
    return [] if reviewed else focus_candidates(rows), bulletins


def _remaining_story(row, story):
    values = {(kind, value, unit, status) for kind, value, unit, _, status in atoms(story)}
    facts = [fact for fact in row.get("facts", [])
             if tuple(fact.get(k) for k in ("kind", "value", "unit", "status")) in values]
    return {**row, "title": story, "standard_title": story, "headline": story, "summary": story + "。",
            "event": story, "action": "", "event_time": None, "facts": facts, "original_title": "",
            "entities": [], "object": "", "location": "", "stage": "", "progress": [], "time_precision": None}


def _checked(proposal, members, audit, *, focused=False):
    members = _resolve_bounds(members)
    if not members:
        reason = "ambiguous_bounds"
    elif proposal["relation"] == "reaction":
        reason = "reaction"
    elif len(members) > 5 and not focused:
        reason = "too_many_members"
    else:
        reason = next(filter(None, (_conflict(a, b, focused=focused)
                                    for a, b in combinations(members, 2))), None)
    if reason:
        audit["rejected"] += 1
        reasons = audit["rejection_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1
        return []
    if focused or len(members) >= 3:
        return [{**m, "title": m["headline"], "summary": single_story(m["headline"], m["summary"])}
                for m in members]
    return members


def _review_item(key, row):
    return {"id": key, "headline": row["headline"], "copy": single_story(row["headline"], row["summary"]),
            "time": row.get("event_time"), "action": row.get("action"), "category": row.get("primary_category")}


def _review_snapshot(snapshot, service_factory):
    """Old digests need a full review. Recheck only overlapping evidence on reviewed editions."""
    events = snapshot["events"]
    audit = {"state": "skipped", "rejected": 0, "merges": 0, "groups": [], "candidates": 0,
             "before": len(events), "after": len(events), "rejection_reasons": {}}
    candidates = {}
    for index, event in enumerate(events, 1):
        if (event.get("no_chinese_copy") or event.get("fact_conflicts")
                or any(f.get("disputed") for f in event.get("facts", []))):
            continue
        headline = plain(event.get("headline") or event.get("standard_title"))
        summary = plain(event.get("summary"))
        if has_chinese(headline) or has_chinese(summary):
            candidates[index] = {**event, "headline": headline, "summary": summary}
    previous = snapshot.get("editorial_review") or []
    focus, bulletins = _focus_legacy(candidates, previous)
    originals = candidates
    if (isinstance(previous, list) and previous and isinstance(previous[-1], dict)
            and previous[-1].get("state") == "complete"):
        tokens = {i: _tokens(e) for i, e in candidates.items()}
        anchors = {i: _anchors(e) for i, e in candidates.items()}
        suspects = set(focus)
        for i, j in combinations(tokens, 2):
            overlap = len(tokens[i] & tokens[j])
            amounts, phrases = anchors[i]
            other_amounts, other_phrases = anchors[j]
            if (overlap >= max(5, .32 * min(len(tokens[i]), len(tokens[j])))
                    or (amounts & other_amounts and phrases & other_phrases)):
                suspects.update((i, j))
        candidates = {i: candidates[i] for i in sorted(suspects)}
    candidates = {i: row for i, row in candidates.items() if i not in bulletins}
    audit["candidates"] = len(candidates)
    if len(candidates) < 2:
        return snapshot, audit
    focus_proposal = None
    refocused = {}
    groups = []
    try:
        service = service_factory()
        if hasattr(service, "request_timeout"):
            service.request_timeout = min(30, service.request_timeout)
        if focus:
            audit["focus_candidates"] = len(focus)
            try:
                raw = service.review_digest_selection([
                    {**_review_item(i, candidates[i]), "focus_id": focus[0]} for i in focus
                ])
                choices = list(editorial_groups(raw, {i: candidates[i] for i in focus}, audit))
                if len(choices) == 1 and focus[0] in choices[0][0]["ids"]:
                    proposal, members = choices[0]
                    if members := _checked(proposal, members, audit, focused=True):
                        focus_proposal = proposal
                        groups.append((proposal, members))
                        for i, parts in bulletins.items():
                            if covered_lead(parts, members):
                                refocused[i] = _remaining_story(originals[i], parts[2])
            except Exception as exc:
                logger.warning("Podcast lead comparison unavailable: %s", type(exc).__name__)
                audit["focus_failed"] = True
        reserved = set(focus_proposal["ids"]) if focus_proposal else set()
        remaining = {i: row for i, row in candidates.items() if i not in reserved}
        # The retained story can itself have a fuller report in another
        # section. Only offer the isolated text to the remaining review.
        for i, extra in refocused.items():
            cue = comparison_cues(extra)
            for j, other in originals.items():
                if j in reserved or j in bulletins:
                    continue
                if shared_evidence(cue, comparison_cues({**other, "title": other["headline"]})):
                    remaining.update({i: extra, j: other})
        audit["candidates"] = len(reserved) + len(remaining)
        if len(remaining) >= 2:
            proposals = service.review_digest_selection([_review_item(i, row) for i, row in remaining.items()])
            if not isinstance(proposals, list):
                raise ValueError("Invalid editorial groups")
            for proposal, members in editorial_groups(proposals, remaining, audit):
                if members := _checked(proposal, members, audit):
                    groups.append((proposal, members))
        audit["state"] = "complete"
    except Exception as exc:
        logger.warning("Podcast optional review unavailable: %s", type(exc).__name__)
        if not groups:
            audit["state"] = "failed"
            return snapshot, audit
        audit["state"] = "partial"
    merged = {row["event_id"]: row for row in refocused.values()}
    if merged:
        audit["refocused"] = list(merged)
    removed = set()
    reasons = audit["rejection_reasons"]
    invalid = audit["rejected"] - sum(reasons.values())
    if invalid:
        reasons["invalid_or_overlapping"] = invalid
    for proposal, members in groups:
        lead = None
        if proposal is focus_proposal:
            lead = candidates[focus[0]]["event_id"]
        elif refocused.keys() & set(proposal["ids"]):
            full = [row for row in members if row["event_id"] not in merged]
            if full:
                lead = max(full, key=lambda row: (row["score"], -row["position"]))["event_id"]
        row = _combine(members, lead)
        row.pop("_comparison_title", None)
        merged[row["event_id"]] = row
        removed.update(row["merged_event_ids"])
        audit["groups"].append({"primary": row["event_id"], "absorbed": row["merged_event_ids"],
                                "relation": proposal["relation"],
                                "headlines": {m["event_id"]: m["headline"] for m in members}})
    if not removed:
        return snapshot, audit
    audit["merges"] = len(removed)
    audit["after"] = len(events) - len(removed)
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
