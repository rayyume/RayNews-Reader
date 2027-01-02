"""Shared article listing. Only the authenticated web service passes AI access."""

from html import unescape
import json
import re

from news_schema import SOURCE_TITLE_SQL, source_article_title
from source_categories import UNCATEGORIZED, apply_article_source_labels

SOURCE_EXPR = "COALESCE(NULLIF(articles.group_source, ''), NULLIF(articles.feed_source, ''), articles.source)"
LIST_FIELDS = f"""id, title, original_title, title_source, {SOURCE_EXPR} AS source,
    feed_source, group_source, publisher_domain, origin_source,
    time, date, timestamp, thumb, has_full_content, telegraph_url, summary"""

_DISPLAY_ATTRIBUTION_RE = re.compile(
    r"(?is)(?:"
    r"\s*<p[^>]*>\s*(?:出处\s*[:：]\s*|via\s*)"
    r"(?:<a\b[^>]*>.*?</a>|[^<\r\n]{1,80})\s*</p>\s*|"
    r"(?:^|[\r\n])\s*(?:出处\s*[:：]\s*|via\s*)"
    r"(?:<a\b[^>]*>.*?</a>|[^\r\n]{1,80})\s*"
    r")$"
)


def strip_display_attribution(value: str | None) -> str | None:
    if not value:
        return value
    cleaned = value
    while True:
        next_value = _DISPLAY_ATTRIBUTION_RE.sub("", cleaned).rstrip()
        if next_value == cleaned:
            return cleaned
        cleaned = next_value


def clean_article_metadata(item):
    item["title"] = source_article_title(item)
    if "summary" in item:
        item["summary"] = strip_display_attribution(item["summary"])
    return item


# Preserve words split across inline tags, but do not concatenate paragraphs.
_NON_TEXT = re.compile(r"<!--.*?-->|<(script|style|iframe|object)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_TAG = re.compile(r"""</?([a-zA-Z][\w:-]*)\b(?:[^<>"']|"[^"]*"|'[^']*')*>""")
_BLOCKS = frozenset("article p div br hr li h1 h2 h3 h4 h5 h6 td th blockquote pre figure figcaption".split())


def _tag_separator(match):
    return " " if match[1].lower() in _BLOCKS else ""


def _body_contains(value, term, translated):
    if not value:
        return False
    if translated:
        value = value.strip()
        if value.startswith("{"):
            try:
                value = json.loads(value).get("html")
            except (ValueError, RecursionError):
                return False
            if not isinstance(value, str):
                return False
        elif not value.startswith("<"):
            return False
    if "<" in value:
        value = _TAG.sub(_tag_separator, _NON_TEXT.sub("", value))
    return term in unescape(value).lower()


def _rank_expression(access, full):
    # CASE short-circuits on the first match. Only include authorized columns.
    fields = []
    translated = access.get("view_title_translation")
    shortened = access.get("view_title_shortening")
    if translated and shortened:
        fields.append((1, "ai.translated_title_summary"))
    if translated:
        fields.append((2, "ai.title_translation"))
    if shortened:
        fields.append((3, "ai.title_summary"))
    fields.append((4, SOURCE_TITLE_SQL))
    if access.get("view_summary"):
        fields.append((5, "ai.summary"))
    fields.extend([(6, "articles.summary"), (7, SOURCE_EXPR), (7, "articles.origin_source")])
    cases = [f"WHEN instr(lower({field}), :term) THEN {rank}" for rank, field in fields]
    if full:
        cases.append("WHEN body_contains(articles.body_html, :term, 0) THEN 8")
        if access.get("view_translation"):
            cases.append("WHEN body_contains(ai.translation, :term, 1) THEN 8")
    return "CASE " + " ".join(cases) + " END"


def read_article_page(conn, query, page, size, *, access=None, full=False, since=None,
                      article_date="", sources=(), category="", before=None, after=None):
    clauses, args = [], {}
    if article_date:
        clauses.append("date = :date")
        args["date"] = article_date
    if sources:
        placeholders = ",".join(f":source{i}" for i in range(len(sources)))
        clauses.append(f"{SOURCE_EXPR} IN ({placeholders})")
        args.update({f"source{i}": source for i, source in enumerate(sources)})
    if category:
        if category == UNCATEGORIZED:
            clauses.append(
                f"({SOURCE_EXPR} IN "
                "(SELECT source FROM source_categories WHERE category = :category) "
                "OR NOT EXISTS (SELECT 1 FROM source_categories sc "
                f"WHERE sc.source = {SOURCE_EXPR}))"
            )
        else:
            clauses.append(
                f"{SOURCE_EXPR} IN "
                "(SELECT source FROM source_categories WHERE category = :category)"
            )
        args["category"] = category
    if since:
        clauses.append("timestamp >= :since")
        args["since"] = int(since)
    if after is not None:
        clauses.append("(timestamp,id) > (:newer_stamp,:newer_id)")
        args.update(newer_stamp=after[0], newer_id=after[1])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    offset = 0 if since else (page - 1) * size
    args.update(size=size, offset=offset)
    if query:
        if full and access is None:
            raise ValueError("Full search requires an authenticated reader")
        if full:
            conn.create_function("body_contains", 3, _body_contains, deterministic=True)
        rank = _rank_expression(access or {}, full)
        join = "LEFT JOIN ai_results ai ON ai.article_id=articles.id" if access is not None else ""
        args["term"] = query.lower()
        # Keep only the sort keys while ranking. Count and page the same snapshot.
        rows = conn.execute(f"""
            WITH scored AS MATERIALIZED (
                SELECT articles.id AS aid, articles.timestamp AS published, {rank} AS search_rank
                FROM articles {join}{where}
            ), page_ids AS (
                SELECT aid, search_rank FROM scored WHERE search_rank IS NOT NULL
                ORDER BY search_rank, published DESC, aid DESC LIMIT :size OFFSET :offset
            )
            SELECT {LIST_FIELDS}, page_ids.search_rank, totals.match_count
            FROM (SELECT COUNT(search_rank) AS match_count FROM scored) totals
            LEFT JOIN page_ids ON 1=1 LEFT JOIN articles ON articles.id=page_ids.aid
            ORDER BY page_ids.search_rank, articles.timestamp DESC, articles.id DESC
        """, args).fetchall()
        # The aggregate still yields one row on an empty or out-of-range page.
        total = rows[0]["match_count"]
        if rows[0]["id"] is None:
            rows = []
    else:
        # Keep the original filter for total. A keyset boundary remains valid
        # even when newer rows are inserted or the anchor itself is deleted.
        page_where = where
        if before is not None:
            page_where += (" AND " if where else " WHERE ") + "(timestamp,id) < (:stamp,:anchor)"
            args.update(stamp=before[0], anchor=before[1], offset=0)
        rows = conn.execute(
            f"SELECT {LIST_FIELDS} FROM articles{page_where} ORDER BY timestamp DESC, id DESC LIMIT :size OFFSET :offset",
            args,
        ).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM articles{where}", args).fetchone()[0]

    items = [clean_article_metadata(dict(row)) for row in rows]
    for item in items:
        item.pop("match_count", None)
    return apply_article_source_labels(conn, items), total
