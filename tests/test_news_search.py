import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import refresh_server


def _setup_news_db(tmp_path):
    db_path = tmp_path / "news.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            feed_source TEXT NOT NULL DEFAULT '',
            origin_source TEXT NOT NULL DEFAULT '',
            time TEXT DEFAULT '',
            date TEXT DEFAULT '',
            timestamp INTEGER NOT NULL DEFAULT 0,
            thumb TEXT DEFAULT '',
            has_full_content INTEGER DEFAULT 0,
            telegraph_url TEXT DEFAULT '',
            body_html TEXT DEFAULT '',
            summary TEXT DEFAULT ''
        )
    """)
    rows = [
        (1, "OpenAI releases model", "Tech Feed", "Tech Feed", "OpenAI", "10:00", "2026-06-07", 300, "", 1, "", "", "New reasoning model details"),
        (2, "Markets rally", "Biz Feed", "Biz Feed", "Reuters", "09:00", "2026-06-07", 200, "", 0, "", "", "Stocks rise after earnings"),
        (3, "Local weather", "City Feed", "City Feed", "", "08:00", "2026-06-06", 100, "", 0, "", "", "Sunny day"),
    ]
    conn.executemany(
        "INSERT INTO articles "
        "(id, title, source, feed_source, origin_source, time, date, timestamp, thumb, "
        "has_full_content, telegraph_url, body_html, summary) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("""
        CREATE TABLE source_categories (
            source TEXT PRIMARY KEY,
            category TEXT NOT NULL DEFAULT 'Info',
            label TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            confidence REAL,
            reason TEXT DEFAULT '',
            sample_titles TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.executemany(
        "INSERT INTO source_categories (source, category, label, status) VALUES (?, ?, ?, 'manual')",
        [
            ("Tech Feed", "Tech", "Tech Feed"),
            ("Biz Feed", "Biz", "Biz Feed"),
            ("City Feed", "Info", "City Feed"),
        ],
    )
    conn.commit()
    conn.close()

    refresh_server.DB_FILE = db_path
    refresh_server._schema_ready = False
    return db_path


def _api_news(params):
    return json.loads(refresh_server.api_news_list(params).decode("utf-8"))


def test_api_news_search_matches_title_source_origin_and_summary(tmp_path):
    _setup_news_db(tmp_path)

    assert [item["id"] for item in _api_news({"q": ["openai"]})["items"]] == [1]
    assert [item["id"] for item in _api_news({"q": ["biz feed"]})["items"]] == [2]
    assert [item["id"] for item in _api_news({"q": ["reuters"]})["items"]] == [2]
    assert [item["id"] for item in _api_news({"q": ["sunny"]})["items"]] == [3]


def test_api_news_search_keeps_empty_query_and_pagination_compatible(tmp_path):
    _setup_news_db(tmp_path)

    empty = _api_news({"q": ["   "], "page": ["1"], "size": ["2"]})
    assert empty["total"] == 3
    assert [item["id"] for item in empty["items"]] == [1, 2]

    paged = _api_news({"q": ["feed"], "page": ["2"], "size": ["1"]})
    assert paged["total"] == 3
    assert paged["page"] == 2
    assert paged["size"] == 1
    assert [item["id"] for item in paged["items"]] == [2]


def test_api_news_search_handles_special_characters(tmp_path):
    _setup_news_db(tmp_path)

    result = _api_news({"q": ["%'_"]})
    assert result["total"] == 0
    assert result["items"] == []


def test_chronological_cursor_survives_simultaneous_insert_and_removal(tmp_path):
    path = _setup_news_db(tmp_path)
    first = _api_news({"cursor": ["start"], "size": ["1"]})
    assert first["next_cursor"] == "300:1"
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM articles WHERE id=1")
        conn.execute("INSERT INTO articles(id,title,timestamp) VALUES (4,'new',400),(5,'tie',200)")
    second = _api_news({"cursor": [first["next_cursor"]], "page": ["2"], "size": ["1"]})
    assert [item["id"] for item in second["items"]] == [5]
    assert second["total"] == 4
    last = _api_news({"cursor": [second["next_cursor"]], "page": ["3"]})
    assert [item["id"] for item in last["items"]] == [2, 3]
    assert last["next_cursor"] == ""
    assert "error" in _api_news({"cursor": ["-1:2"]})
    assert "error" in _api_news({"cursor": ["start"], "q": ["search"]})


def test_newer_count_uses_same_filters_and_tiebreaker(tmp_path):
    path = _setup_news_db(tmp_path)
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO articles(id,title,timestamp,source) VALUES (?,?,?,?)",
                       [(4, "same second", 300, "QA"), (5, "new", 301, "QA"), (6, "other", 400, "Other")])
    result = _api_news({"after": ["300:1"], "source": ["QA"], "size": ["1"], "cursor": ["start"]})
    assert result["after"] == "300:1" and result["total"] == 2
    assert [item["id"] for item in result["items"]] == [5]
    assert result["next_cursor"] == "301:5"
    other = _api_news({"after": ["300:1"], "source": ["QA"], "cursor": [result["next_cursor"]]})
    assert other["total"] == 2 and [item["id"] for item in other["items"]] == [4]
    assert _api_news({"after": ["400:6"]})["total"] == 0
    assert "after" not in _api_news({})
    for invalid in ("not-a-pair", "0:-1", "-1:1", "0:0", "1_0:1", "0:+1", f"0:{2**63}", f"{2**63}:1"):
        assert "error" in _api_news({"after": [invalid]})
    assert "error" in _api_news({"after": ["300:1"], "since": ["1"]})
    assert "error" in _api_news({"after": ["300:1"], "q": ["news"]})


def test_cursor_and_filtered_count_share_one_snapshot(tmp_path, monkeypatch):
    path = _setup_news_db(tmp_path)
    params = {"category": ["Tech"], "date": ["2026-06-07"], "source": ["Tech Feed", "Biz Feed"],
              "cursor": ["start"], "after": ["0:1"], "size": ["1"]}
    def refresh_before_count(sql):
        if sql.startswith("SELECT COUNT(*) FROM articles"):
            with sqlite3.connect(path) as writer:
                writer.execute("INSERT INTO articles(id,source,date,timestamp) VALUES "
                               "(4,'Tech Feed','2026-06-07',400),(5,'Tech Feed','2026-06-06',500)")

    with monkeypatch.context() as patch:
        reader = refresh_server.get_db()
        reader.set_trace_callback(refresh_before_count)
        patch.setattr(refresh_server, "get_db", lambda: reader)
        first = _api_news(params)
    assert first["total"] == 1 and first["next_cursor"] == ""
    assert [item["id"] for item in first["items"]] == [1]
    updated = _api_news(params)
    assert updated["total"] == 2 and updated["next_cursor"] == "400:4"


def test_uncategorized_filter_includes_sources_not_yet_registered(tmp_path):
    db_path = _setup_news_db(tmp_path)
    _api_news({})  # Complete schema initialization before simulating a new source.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE source_categories SET category = 'Uncategorized' WHERE source = 'Biz Feed'")
        conn.execute("DELETE FROM source_categories WHERE source = 'City Feed'")
        # Exercise the legacy source fallback inside the correlated subquery.
        conn.execute("UPDATE articles SET group_source = '', feed_source = '' WHERE id = 3")
    pending = _api_news({"category": ["Uncategorized"], "size": ["1"]})
    assert pending["total"] == 2
    assert [item["id"] for item in pending["items"]] == [2]
    page2 = _api_news({"category": ["Uncategorized"], "size": ["1"], "page": ["2"]})
    assert [item["id"] for item in page2["items"]] == [3]
    assert _api_news({"category": ["Info"]})["items"] == []
    assert [item["id"] for item in _api_news({"category": ["Tech"]})["items"]] == [1]
    recent = _api_news({"category": ["Uncategorized"], "since": ["150"]})
    assert [item["id"] for item in recent["items"]] == [2]


def test_api_news_filters_category_and_source_before_paginating(tmp_path):
    _setup_news_db(tmp_path)

    tech = _api_news({"category": ["Tech"], "page": ["1"], "size": ["1"]})
    assert tech["total"] == 1
    assert [item["id"] for item in tech["items"]] == [1]

    selected = _api_news({
        "source": ["Tech Feed", "City Feed"],
        "page": ["1"],
        "size": ["1"],
    })
    assert selected["total"] == 2
    assert [item["id"] for item in selected["items"]] == [1]

    selected_page_2 = _api_news({
        "source": ["Tech Feed", "City Feed"],
        "page": ["2"],
        "size": ["1"],
    })
    assert [item["id"] for item in selected_page_2["items"]] == [3]


def test_api_news_filters_by_date_for_lightweight_daily_count(tmp_path):
    _setup_news_db(tmp_path)
    result = _api_news({"date": ["2026-06-07"], "page": ["1"], "size": ["1"]})
    assert result["total"] == 2
    assert len(result["items"]) == 1


def test_authorized_search_respects_each_visible_field_and_paginates(tmp_path, monkeypatch):
    import ai_access
    import models
    import web_server

    db_path = _setup_news_db(tmp_path)
    models.close_db()
    monkeypatch.setattr(models, "DB_FILE", tmp_path / "accounts.db")
    monkeypatch.setattr(web_server, "NEWS_DB", str(db_path))
    user_id = models.create_user("reader@example.test", "pw", "reader")["id"]
    headers = {"Authorization": "Bearer " + web_server.create_token(user_id, "user")}
    client = web_server.app.test_client()
    assert web_server._init_ai_results_table()
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE articles SET title='Geely plans to build another factory' WHERE id=1")
        db.execute("UPDATE articles SET title='吉利汽车', timestamp=300 WHERE id=2")
        db.execute("""INSERT INTO ai_results(article_id, title_translation, title_summary,
                   translated_title_summary, summary, translation)
                   VALUES (1, '吉利准备建造另一个工厂', 'Expansion', '再建新厂',
                           '吉利新厂预计创造就业机会', '{"html":"译文正文"}')""")
        db.execute("INSERT INTO ai_results(article_id,title_translation) VALUES(2,'吉利汽车')")

    def search(query, **params):
        resp = client.get("/ai/search", query_string={"q": query, **params}, headers=headers)
        assert resp.status_code == 200, resp.data
        assert resp.headers["Cache-Control"] == "private, no-store"
        return resp.get_json()

    def enable(**prefs):
        assert client.put("/settings", headers=headers, json=prefs).status_code == 200

    try:
        assert client.get("/ai/search?q=Geely").status_code == 401
        assert client.get("/ai/search?size=201&q=Geely", headers=headers).status_code == 400
        assert search("GEELY")["total"] == 1
        assert search("工厂", view_title_translation=1)["total"] == 0
        ai_access.set_permissions(user_id, dict(translation=True, title_shortening=True, summary=True))
        assert search("工厂")["total"] == 0
        enable(view_title_translation=True)
        assert search("工厂")["total"] == 1
        assert search("再建")["total"] == search("就业")["total"] == 0
        enable(view_title_shortening=True, view_summary=True)
        for word in ("geely", "工厂", "expansion", "再建", "就业"):
            result = search(word)
            assert [item["id"] for item in result["items"]] == [1]
            assert "就业" not in str(result["items"]) and "新厂" not in str(result["items"])
        assert search("译文正文")["total"] == 0
        assert search("译文正文", mode="full")["total"] == 0
        enable(view_translation=True)
        assert search("译文正文", mode="full")["total"] == 1
        assert search("译文正文")["total"] == 0
        assert search("吉利", size=1)["total"] == 2
        assert [search("吉利", size=1, page=i)["items"][0]["id"] for i in (1, 2)] == [2, 1]
        assert search("吉利", size=1, page=3)["total"] == 2
        assert _api_news({"q": ["吉利"]})["total"] == 1
        assert _api_news({"q": ["就业"]})["total"] == 0
        ai_access.set_permissions(user_id, {"translation": False})
        assert search("工厂")["total"] == search("再建")["total"] == 0
        assert search("Expansion")["total"] == 1
        enable(view_summary=False)
        assert search("就业")["total"] == 0
    finally:
        models.close_db()


def test_ranked_pages_short_circuit_and_only_search_visible_text(tmp_path):
    from news_search import read_article_page

    db_path = _setup_news_db(tmp_path)
    _api_news({})
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE ai_results(article_id INTEGER PRIMARY KEY, title_translation TEXT,
                      title_summary TEXT, translated_title_summary TEXT, summary TEXT, translation TEXT)""")
        db.executemany("INSERT INTO articles(id, timestamp) VALUES (?, ?)", [(i, i) for i in range(4, 12)])
        db.executemany("INSERT INTO ai_results(article_id) VALUES (?)", [(i,) for i in range(1, 12)])
        for rank, field in enumerate(("translated_title_summary", "title_translation", "title_summary"), 1):
            db.execute(f"UPDATE ai_results SET {field}='吉利' WHERE article_id=?", (rank,))
        db.execute("UPDATE articles SET title='吉利' WHERE id=4")
        db.execute("UPDATE ai_results SET summary='吉利' WHERE article_id IN (1,5)")
        db.execute("UPDATE articles SET summary='吉利' WHERE id=6")
        db.execute("UPDATE articles SET origin_source='吉利' WHERE id=7")
        db.execute("UPDATE articles SET body_html='<p>吉<strong>利</strong></p>' WHERE id=8")
        db.execute("UPDATE ai_results SET translation=? WHERE article_id=9",
                   (json.dumps({"html": "<p>吉&#21033;</p>"}),))
        db.execute("UPDATE ai_results SET translation='<p>吉利</p>' WHERE article_id=10")
        db.execute("""UPDATE articles SET body_html='<p><a href="吉利">链接</a></p><script>吉利</script>'
                      WHERE id=11""")
        db.execute("UPDATE ai_results SET translation=? WHERE article_id=11",
                   (json.dumps({"title": "吉利", "html": "<p>汽车</p>"}),))
        db.execute("UPDATE articles SET timestamp=id")
        access = dict(view_title_translation=True, view_title_shortening=True,
                      view_summary=True, view_translation=True)
        smart, total = read_article_page(db, "吉利", 1, 30, access=access)
        assert total == 7
        assert [item["id"] for item in smart] == list(range(1, 8))
        pages = [read_article_page(db, "吉利", page, 3, access=access, full=True) for page in range(1, 5)]
        assert all(total == 10 for _, total in pages)
        hits = [item for rows, _ in pages for item in rows]
        assert [item["id"] for item in hits] == [1, 2, 3, 4, 5, 6, 7, 10, 9, 8]
        assert all("body_html" not in item and "translation" not in item for item in hits)
        access["view_translation"] = False
        assert read_article_page(db, "吉利", 1, 30, access=access, full=True)[1] == 8
    assert _api_news({"q": ["吉利"], "mode": ["full"]})["total"] == 3
