import pytest

import fetcher


OLD = "调研纪要 | 示例股份 ("
END = ")：新项目启动，计划扩大产能"
TITLE = OLD + "0123.HK" + END
HTML = f'<b><u>{OLD}</u></b><a href="http://0123.HK/"><b><u>0123.HK</u></b></a><b><u>{END}</u></b><br><br>正文内容。'


def message(html):
    page = ('<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="example_feed/101">'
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
    stored = conn.execute("SELECT title,body_html,summary FROM articles WHERE id=101").fetchone()
    assert tuple(stored) == (expected, msg["html"], msg["text"][:250])
    conn.close()
