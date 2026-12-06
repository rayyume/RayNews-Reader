import json

import pytest

import fetcher
import refresh_server


OLD = "调研纪要 | 中国建筑兴业 ("
END = ")：全链条能力重构BIPV产业逻辑，智慧能源转型打开长期成长空间"
TITLE = OLD + "0830.HK" + END
HTML = f'<b><u>{OLD}</u></b><a href="http://0830.HK/"><b><u>0830.HK</u></b></a><b><u>{END}</u></b><br><br>正文内容。'


def message(html):
    page = ('<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="raysrss/424318">'
            f'<div class="tgme_widget_message_text">{html}</div></div></div>')
    return fetcher.parse_messages(page)[0]


@pytest.mark.parametrize("html,expected", [
    (HTML, TITLE),
    ("<div>短</div><p>Hello <i>there</i>, world!</p><p>Next line</p>", "Hello there, world!"),
    ("<div>短</div>", "短"),
    ("<p>短</p><div>小</div>", "短\n小"),
    ("<b>Hello</b> <i>there</i>&nbsp;<u>world!</u><br>Next line", "Hello there\xa0world!"),
    ("普通消息完整第一行\n消息第二行", "普通消息完整第一行"),
])
def test_ingest_title_uses_visible_lines(html, expected, tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "DB_FILE", tmp_path / "news.db")
    conn = fetcher.init_db()
    msg = message(html)
    entry = fetcher.process_message(msg, msg["id"])
    fetcher.upsert_articles(conn, [entry])
    stored = conn.execute("SELECT title,body_html,summary FROM articles WHERE id=424318").fetchone()
    assert tuple(stored) == (expected, msg["html"], msg["text"][:250])
    conn.close()


@pytest.mark.parametrize("mode", ["success", "ineligible", "unavailable"])
def test_fetch_cycle_evicts_detail_cache_after_committing_title_repair(tmp_path, monkeypatch, mode):
    path = tmp_path / "news.db"
    monkeypatch.setattr(fetcher, "DB_FILE", path)
    monkeypatch.setattr(fetcher, "FETCH_JOB_ID", "")
    monkeypatch.setattr(fetcher, "load_state", lambda: {"last_seen_id": 424318})
    monkeypatch.setattr(fetcher, "_set_fetch_phase", lambda *args: None)
    monkeypatch.setattr(fetcher, "backfill_missing_fulltext", lambda conn: None)
    monkeypatch.setattr(refresh_server, "DB_FILE", path)
    refresh_server.clear_article_cache()
    conn = fetcher.init_db()
    entry = fetcher.process_message(message(HTML), 424318)
    entry["title"] = OLD
    if mode == "ineligible":
        entry["original_title"] = OLD
    fetcher.upsert_articles(conn, [entry])
    conn.close()
    assert json.loads(refresh_server.api_news_detail(424318))["title"] == OLD
    calls = []

    def evict(url, *, params, timeout, allow_redirects):
        assert url == "http://127.0.0.1:8081/internal/cache-evict"
        assert params == {"id": 424318}
        assert 0 < timeout <= 3
        assert not allow_redirects
        with fetcher.sqlite3.connect(path) as db:
            assert db.execute("SELECT title FROM articles WHERE id=424318").fetchone()[0] == TITLE
        calls.append("evict")
        if mode == "unavailable":
            raise fetcher.requests.exceptions.ConnectionError("service unavailable")
        assert refresh_server.api_cache_evict({"id": ["424318"]})[1] == 200

    def fetch_messages(state):
        calls.append("fetch")
        return [], state["last_seen_id"]

    monkeypatch.setattr(fetcher.requests, "get", evict)
    monkeypatch.setattr(fetcher, "fetch_all_new_messages", fetch_messages)
    try:
        fetcher.run()
        assert calls == (["fetch"] if mode == "ineligible" else ["evict", "fetch"])
        cached_title = TITLE if mode == "success" else OLD
        assert json.loads(refresh_server.api_news_detail(424318))["title"] == cached_title
    finally:
        refresh_server.clear_article_cache()


def test_guarded_title_repair_is_visible_to_list_detail_and_poll(tmp_path, monkeypatch):
    path = tmp_path / "news.db"
    monkeypatch.setattr(fetcher, "DB_FILE", path)
    monkeypatch.setattr(refresh_server, "DB_FILE", path)
    conn = fetcher.init_db()
    entry = fetcher.process_message(message(HTML), 424318)
    entry["title"] = OLD
    fetcher.upsert_articles(conn, [entry])
    assert fetcher.repair_known_telegram_title(conn)["new"] == TITLE
    conn.execute("CREATE TABLE ai_results(article_id INTEGER PRIMARY KEY,title_summary TEXT)")
    conn.execute("INSERT INTO ai_results VALUES (424318,'精简标题')")
    conn.commit()
    assert fetcher.repair_known_telegram_title(conn, apply=True) is None
    conn.execute("DELETE FROM ai_results")
    conn.execute("UPDATE articles SET title_source='manual'")
    conn.commit()
    assert fetcher.repair_known_telegram_title(conn, apply=True) is None
    conn.execute("UPDATE articles SET title_source=NULL")
    conn.commit()
    assert fetcher.repair_known_telegram_title(conn, apply=True)["old"] == OLD
    assert fetcher.repair_known_telegram_title(conn, apply=True) is None
    conn.close()
    updates = json.loads(refresh_server.api_title_updates({"since": ["2020-01-01"]}))
    latest = json.loads(refresh_server.api_news_list({}))["items"][0]
    detail = json.loads(refresh_server.api_news_detail(424318))
    for item in (updates["items"][0], latest, detail):
        assert item["title"] == item["original_title"] == TITLE
    refresh_server.clear_article_cache()


def test_title_repair_preserves_caller_transaction(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "DB_FILE", tmp_path / "news.db")
    conn = fetcher.init_db()
    entry = fetcher.process_message(message(HTML), 424318)
    entry["title"] = OLD
    fetcher.upsert_articles(conn, [entry])

    conn.execute("UPDATE articles SET original_title=?, summary='uncommitted' WHERE id=424318", (OLD,))
    assert fetcher.repair_known_telegram_title(conn) is None
    assert fetcher.repair_known_telegram_title(conn, apply=True) is None
    assert tuple(conn.execute(
        "SELECT title, original_title, summary FROM articles WHERE id=424318"
    ).fetchone()) == (OLD, OLD, "uncommitted")

    conn.execute("UPDATE articles SET original_title=? WHERE id=424318", (TITLE,))
    candidate = fetcher.repair_known_telegram_title(conn)
    assert candidate == {"id": 424318, "old": OLD, "new": TITLE}
    assert conn.in_transaction
    assert conn.execute("SELECT title FROM articles WHERE id=424318").fetchone()[0] == OLD
    assert fetcher.repair_known_telegram_title(conn, apply=True) == candidate
    assert conn.in_transaction
    assert fetcher.repair_known_telegram_title(conn, apply=True) is None
    conn.rollback()
    assert tuple(conn.execute(
        "SELECT title, original_title, summary FROM articles WHERE id=424318"
    ).fetchone()) == (OLD, None, entry["summary"])
    conn.close()
