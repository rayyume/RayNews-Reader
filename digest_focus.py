"""Find direct comparisons for crowded news days and isolate explicit roundups."""

from dataclasses import dataclass
from itertools import combinations
from os.path import commonprefix
import re

from digest_facts import atoms, compatible, has_chinese, plain


def story_heading(value):
    """A feed's topic tags alone cannot identify a particular story."""
    text = str(value or "").strip()
    return "" if re.fullmatch(r"(?:[#＃][\w-]+[#＃]?\s*)+", text) else text


def tokens(value):
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[.-][a-z0-9]+)*", value.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            yield from (word[i:i+2] for i in range(len(word) - 1))
        elif len(word) > 1:
            yield word


# A reporting verb appended to a name, or the words around a casualty
# count, can provide several spurious adjacent n-grams. Keep that material
# in the facts and original evidence sent to the editor.
_REPORTING = re.compile(
    r"宣布|表示|指出|声称|通报|透露"
    r"|(?:造成|导致|致)?(?:至少|多达|约|超|逾|近)?[0-9零一二两三四五六七八九十百千]+"
    r"[余多]?[人名](?:受伤|遇难|失踪|死亡|获救|丧生)"
)


# Entity extraction may be unavailable. A company or institution at the
# start of both headlines still cannot supply all the evidence for a merge.
_ORG_SUFFIX = re.compile(r"集团|公司|协会|大学|委员会|研究院|基金会|银行")


def organization_prefixes(title):
    # Keep nested prefixes. In "…集团出售子公司" the final 公司 belongs
    # to the object and must not obscure the shorter shared subject.
    head = re.match(r"[\u3400-\u9fffa-zA-Z0-9]{4,40}", title)
    if not head:
        return set()
    return {title[:m.end()] for m in _ORG_SUFFIX.finditer(head[0]) if m.start() >= 2}


@dataclass
class _Cues:
    words: set[str]
    phrases: set[str]
    names: set[str]
    head: set[str]
    summary: str


def comparison_cues(row):
    """Index original evidence, excluding generated edition copy and publisher metadata."""
    # Use inferred objects and locations for retrieval, not as extra proof.
    fields = ("title", "standard", "original")
    source = " ".join(dict.fromkeys(text for k in fields if (text := story_heading(row.get(k)))))
    heading = _REPORTING.sub(" ", (source or story_heading(row.get("event"))).casefold())
    summary = (row.get("summary") or "").casefold()
    text = heading + " " + _REPORTING.sub(" ", summary)
    words = set(tokens(text))
    phrases = {word[i:i+3] for word in re.findall(r"[\u3400-\u9fff]{3,}", text)
               for i in range(len(word) - 2)}
    phrases.update(w for w in words if w.isascii() and len(w) >= 3)
    # Use the same equivalent intentions as the stage check in compatible().
    for kind, stage, _, _, status in atoms("。".join((row.get("title") or "", row.get("action") or ""))):
        if kind == "stage" and status == "planned" and stage in {"signed", "no_veto"}:
            phrases.add("bill-intention")
    names = {s.casefold() for s in row.get("entities") or []
             if isinstance(s, str) and s.strip() and s.casefold() in text}
    names.update(organization_prefixes(heading))
    return _Cues(words, phrases, names, set(tokens(heading)), re.sub(r"\W", "", summary))


def shared_evidence(left, right, *, secondary=False):
    """Veto unsupported AI matches. Lexical overlap can never authorize a merge."""
    shared = left.words & right.words
    common_names = left.names & right.names
    head, other_head = left.head, right.head
    phrases = left.phrases & right.phrases
    # An incidental mention in a secondary report cannot speak for an
    # entire group. Require either a shared entity or richer direct overlap.
    if not common_names and (secondary or not head & other_head) and len(shared) < 6:
        return False
    if len(shared) < 6 and min(len(shared & head), len(shared & other_head)) < 2:
        # A weak headline match needs a longer shared expression tied to
        # both headlines, not a name found incidentally in just one body.
        common_head = head & other_head
        if not any(common_head.intersection(tokens(phrase)) for phrase in phrases):
            return False
    if common_names:
        remaining = shared - set(tokens(" ".join(common_names)))
        return len(remaining) >= 2 or bool(
            remaining and (len(common_names) >= 2 or phrases - common_names)
        )
    # A single trigram such as 人受伤 supplies two overlapping bigrams.
    # Require additional context and support from a headline or event signal.
    prominent = shared & (head | other_head)
    if len(prominent) < 2:
        return False
    return (len(shared) >= 6 or (len(shared) >= 3 and bool(phrases))
            or "bill-intention" in phrases)


def corroborated_focus(lead, peers):
    """Two reports with distinct titles and summaries must each support all peers."""
    titles, summaries = set(), set()
    for report in lead:
        title = frozenset(report.head)
        if not title or not report.summary:
            continue
        if all(any(shared_evidence(report, other, secondary=True) for other in group)
               for group in peers):
            titles.add(title)
            summaries.add(report.summary)
            if len(titles) >= 2 and len(summaries) >= 2:
                return True
    return False


def _evidence(title, summary):
    head = set(tokens(title))
    return head, head | set(tokens(summary))


def _overlap(left, right):
    """Bidirectional headline support, not just the same name in two summaries."""
    a, b = left
    x, y = right
    common = len(b & y)
    if min(len(a & y), len(x & b)) < 3 or common < 6:
        return 0
    return 3 * len(a & x) + common


def focus_candidates(rows):
    """Retrieve one dense neighborhood. Only an explicit review may merge it."""
    features = {key: _evidence(row["headline"], row["copy"]) for key, row in rows.items()}
    entities = {key: set(tokens(" ".join(row.get("entities") or []))) for key, row in rows.items()}
    edges = {key: {} for key in features}
    for a, b in combinations(features, 2):
        score = _overlap(features[a], features[b])
        if not score or not compatible(rows[a], rows[b]):
            continue
        # A long shared company name or title prefix can generate many
        # matching bigrams even where the news itself has nothing in common.
        prefix = commonprefix([rows[a]["headline"], rows[b]["headline"]])
        shared = features[a][1] & features[b][1]
        if len(shared - (entities[a] & entities[b]) - set(tokens(prefix))) < 2:
            continue
        edges[a][b] = edges[b][a] = score
    # A broad roundup can share words with many unrelated headlines. Each
    # candidate must match the lead directly and also match one of its peers.
    def angles(key):
        return 1 + len(rows[key].get("angles", []))

    supported = {
        key: [i for i in peers if peers.keys() & edges[i].keys()
              or (angles(key) + angles(i) >= 4 and peers[i] >= 15)]
        for key, peers in edges.items()
    }
    if not supported:
        return []
    def rank(key):
        return (angles(key) + sum(angles(i) for i in supported[key]) if supported[key] else 0,
                len(supported[key]), rows[key].get("article_count", 1), sum(edges[key].values()))

    lead = max(supported, key=rank)
    if rank(lead)[0] < 4:
        return []
    neighbors = sorted(supported[lead], key=lambda k: -edges[lead][k])
    return [lead, *neighbors[:11]]


def excerpt_pair(rows, excerpts):
    """Find one unambiguous full report to compare after a bulletin was split."""
    cues = {key: comparison_cues(row) for key, row in rows.items()}
    pairs = []
    for key in excerpts:
        headline = cues[key].head
        matches = []
        for other in rows:
            if other in excerpts or not shared_evidence(cues[key], cues[other]):
                continue
            overlap = headline & cues[other].words
            if (len(overlap) >= max(5, .3 * len(headline)) and len(overlap & cues[other].head) >= 3
                    and compatible(rows[key], rows[other])):
                matches.append((len(overlap), other, key))
        if len(matches) == 1:
            pairs.append(matches[0])
    return list(max(pairs)[1:]) if pairs else []


_PIVOT = re.compile(r"[；;。]\s*(?:同时|与此同时|另据|另外|此外|另一则消息|另一方面)[，, ]*")
_DEPENDENT = re.compile(r"该|他|她|它|其|这|上述|双方|随后|对此|其中|还|并|但|且|因而|因此|导致|造成|致|将|已|未|称|表示")


def single_story(title, summary):
    """Focus comparisons and merged copy without truncating standalone articles."""
    parts = _PIVOT.split(summary)
    if len(parts) != 2:
        return summary
    first, second = parts
    if (len(first) >= 12 and len(second) >= 10 and not _DEPENDENT.match(second)
            and not atoms(second) and not re.search(r"否认|回应|伤亡|受伤|遇难|死亡|通报|表示|证实|澄清|声称", second)
            and len(set(tokens(title)) & set(tokens(first))) >= 5
            and not set(tokens(second)) & set(tokens(title + " " + first))):
        return first.rstrip("。") + "。"
    return summary


def roundup_parts(article):
    """A separate second headline must also occur verbatim as a standalone sentence."""
    summary = plain(article.get("summary"))
    split = re.split(r"[；;。]\s*", summary.rstrip("。"))
    if len(split) != 2:
        return None
    first, second = split
    if not 10 <= len(second) <= 80 or not has_chinese(second) or _DEPENDENT.match(second):
        return None
    for raw in (article.get("title"), article.get("standard_title")):
        parts = re.split(r"[，,；;|｜]\s*", plain(raw).rstrip("。"))
        if len(parts) != 2 or parts[1] != second:
            continue
        head = parts[0]
        if (len(set(tokens(head)) & set(tokens(first))) >= 4
                and not set(tokens(second)) & set(tokens(head + " " + first))):
            return head, first, second
    return None


def covered_lead(parts, peers):
    """Require two other distinct, compatible reports before dropping a repeated lead."""
    head, first, _ = parts
    leading = _evidence(head, first)
    seen = set()
    for article in peers:
        title = plain(article.get("standard_title") or article.get("title"))
        if title in seen or article.get("roundup"):
            continue
        other = _evidence(title, plain(article.get("summary")))
        if (len(leading[0] & other[1]) >= max(5, .6 * len(leading[0])) and _overlap(leading, other)
                and compatible({"title": head}, article)):
            seen.add(title)
            if len(seen) >= 2:
                return True
    return False


def supplement_summary(summary, accounts):
    """Add one complete, non-redundant account to a fallback digest or script."""
    original = set(tokens(summary))
    alternatives = []
    for order, (text, corroborated) in enumerate(accounts):
        if (not text or len(text) + len(summary) + 1 > 240 or not has_chinese(text)
                or not text.endswith(("。", "！", "。”", "！”"))
                or re.match(r"^(?:此外|同时|这|其|该|因此|对此|他|她|它|其中|而|但|并)", text)):
            continue
        words = set(tokens(text))
        if len(original & words) < 3 or len(words - original) < max(6, .45 * len(words)):
            continue
        attributed = bool(re.search(r"称|表示|通报|指出|宣布|证实|否认|回应|透露", text[:40]))
        if not attributed and not corroborated:
            continue
        rank = (corroborated, text[:3] != summary[:3], attributed, -order)
        alternatives.append((rank, text))
    if not alternatives:
        return summary
    return summary + ("" if summary.endswith(("。", "！", "”")) else "。") + max(alternatives)[1]


def restore_omitted_account(written, title, source, combined):
    """Recover the preselected response if the writer only abridged the lead."""
    if not source or not combined or not combined.startswith(source):
        return written
    extra = combined[len(source):].lstrip("。")
    if not extra or len(written) + len(extra) + 1 > 240:
        return written
    # Do not append to a synthesis that already uses other evidence. Only
    # allow a couple of changed bigrams at the joins of the abridged text.
    words = set(tokens(written))
    new = words - set(tokens(title + " " + source))
    if len(words) < 8 or len(new) > .1 * len(words) or new.intersection(tokens(extra)):
        return written
    return written + ("" if written.endswith(("。", "！", "”")) else "。") + extra
