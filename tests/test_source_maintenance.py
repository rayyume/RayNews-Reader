"""Tests for the read-only source_rows() / write-heavy maintain_source_categories()
split introduced to keep GET /sources fast during a fetch cycle (cold-start fix)."""

from pathlib import Path
import sqlite3

import pytest

import source_categories as sc

ROOT = Path(__file__).resolve().parents[1]


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            title TEXT,
            source TEXT,
            feed_source TEXT,
            origin_source TEXT,
            timestamp INTEGER
        )
        """
    )
    return conn


def _add_article(conn, article_id, feed_source, ts=1):
    conn.execute(
        "INSERT INTO articles (id, title, source, feed_source, origin_source, timestamp) "
        "VALUES (?, ?, ?, ?, '', ?)",
        (article_id, f"t{article_id}", feed_source, feed_source, ts),
    )
    conn.commit()


def test_source_rows_does_not_write(monkeypatch):
    """source_rows() must stay read-only: no discovery, no cleanup on the read path."""
    conn = _make_conn()
    sc.init_source_categories(conn)
    _add_article(conn, 1, "全新来源")

    calls = []
    monkeypatch.setattr(sc, "ensure_article_sources",
                        lambda c: calls.append("ensure") or 0)
    monkeypatch.setattr(sc, "cleanup_stale_source_categories",
                        lambda c: calls.append("cleanup") or 0)

    rows = sc.source_rows(conn)

    assert calls == []  # neither bookkeeping pass ran
    # A brand-new source not yet in source_categories still surfaces via the unlinked query
    assert any(r["source"] == "全新来源" for r in rows)


def test_source_rows_work_does_not_multiply_by_number_of_sources():
    """The read endpoint must aggregate articles once, not rescan them for every source.

    The homepage aborts its first metadata request after eight seconds.  A LEFT JOIN
    on COALESCE(feed_source, source) makes SQLite scan the whole articles table once
    per source because that expression cannot use either source index.
    """
    conn = _make_conn()
    conn.execute("CREATE INDEX idx_source ON articles(source)")
    conn.execute("CREATE INDEX idx_feed_source ON articles(feed_source)")
    conn.executemany(
        "INSERT INTO articles (id, title, source, feed_source, origin_source, timestamp) "
        "VALUES (?, ?, ?, ?, '', ?)",
        (
            (
                article_id,
                f"t{article_id}",
                f"来源{article_id % 100}",
                "" if article_id % 10 == 0 else f"来源{article_id % 100}",
                article_id,
            )
            for article_id in range(1, 5001)
        ),
    )
    conn.commit()
    sc.init_source_categories(conn)
    sc.ensure_article_sources(conn)

    progress_calls = 0

    def count_progress():
        nonlocal progress_calls
        progress_calls += 1
        return 0

    conn.set_progress_handler(count_progress, 1000)
    rows = sc.source_rows(conn)
    conn.set_progress_handler(None, 0)

    by_source = {row["source"]: row for row in rows}
    assert by_source["来源1"]["article_count"] == 50
    # Leave ample SQLite-version headroom while still catching the old
    # source-count × article-count nested scan (more than 5 million VM steps).
    assert progress_calls * 1000 < 500_000


def test_source_rows_bootstraps_tables_on_fresh_db():
    """On a fresh deployment the tables may not exist yet; source_rows must not crash."""
    conn = _make_conn()
    # Note: no init_source_categories() call here.
    rows = sc.source_rows(conn)
    assert isinstance(rows, list)
    # The table should now exist (cheap bootstrap ran).
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='source_categories'"
    ).fetchone()
    assert exists is not None


def test_known_source_identity_does_not_seed_personal_category():
    conn = _make_conn()

    sc.init_source_categories(conn)
    assert conn.execute(
        "SELECT 1 FROM source_categories WHERE source = '少数派'"
    ).fetchone() is None

    _add_article(conn, 101, "少数派")
    sc.init_source_categories(conn)
    row = conn.execute(
        "SELECT category, label, status, reason "
        "FROM source_categories WHERE source = '少数派'"
    ).fetchone()

    assert row is None  # source category discovery is explicit maintenance, no personal presets


def test_custom_categories_and_domain_overrides_are_instance_configurable():
    conn = _make_conn()
    sc.init_source_categories(conn)
    custom = sc.save_category_definition(conn, "Research", "研究", 10)
    assert custom["category"] == "Research"
    assert sc.valid_category(conn, "Research")

    conn.execute(
        "INSERT INTO source_categories (source, category, label, status) "
        "VALUES ('南华早报', 'Research', '南早', 'manual')"
    )
    conn.commit()
    sc.save_category_definition(conn, "Research", "研究", 10, enabled=False,
                                migration_target="News")
    assert not sc.valid_category(conn, "Research")
    assert any(
        item["category"] == "Research" and not item["enabled"]
        for item in sc.category_definitions(conn, include_disabled=True)
    )
    assert conn.execute(
        "SELECT category FROM source_categories WHERE source = '南华早报'"
    ).fetchone()[0] == "News"

    sc.save_publisher_domain(conn, "edition.example.co.uk", "Example Press")
    assert sc.publisher_source_for_domain(conn, "www.example.co.uk") == "Example Press"


def test_deleted_default_category_stays_deleted_after_reinitialization():
    conn = _make_conn()
    sc.init_source_categories(conn)
    sc.delete_category_definition(conn, "News", "Info")
    sc.init_source_categories(conn)
    assert "News" not in {row["category"] for row in sc.category_definitions(conn, True)}


def test_category_read_succeeds_while_another_wal_connection_writes(tmp_path):
    path = tmp_path / "news.db"
    setup = sqlite3.connect(path)
    setup.row_factory = sqlite3.Row
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, source TEXT)")
    sc.init_source_categories(setup)
    setup.close()
    writer = sqlite3.connect(path, timeout=0.01)
    reader = sqlite3.connect(path, timeout=0.01)
    reader.row_factory = sqlite3.Row
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO articles (id, source) VALUES (1, '甲报')")
        assert "News" in {row["category"] for row in sc.category_definitions(reader)}
    finally:
        writer.rollback()
        writer.close()
        reader.close()


def test_delete_source_metadata_removes_group_and_all_connected_aliases():
    conn = _make_conn()
    sc.init_source_categories(conn)
    conn.executemany(
        "INSERT INTO source_categories (source, category, label, status) "
        "VALUES (?, 'Tech', 'Group', 'manual')",
        [("Primary",), ("Variant",), ("Unrelated",)],
    )
    conn.executemany(
        "INSERT INTO user_source_categories "
        "(user_id, source, category, label, status) VALUES (7, ?, 'Biz', 'Custom', 'manual')",
        [("Primary",), ("Variant",), ("Unrelated",)],
    )
    conn.executemany(
        "INSERT INTO source_aliases (alias_source, target_source) VALUES (?, ?)",
        [
            ("Legacy", "Primary"),
            ("Variant", "External"),
            ("Unrelated Alias", "Unrelated"),
        ],
    )
    conn.executemany(
        "INSERT INTO user_source_aliases (user_id, alias_source, target_source) VALUES (7, ?, ?)",
        [
            ("User Legacy", "Primary"),
            ("Variant", "User External"),
            ("User Unrelated", "Unrelated"),
        ],
    )
    conn.commit()

    deleted = sc.delete_source_metadata(conn, ["Primary", "Variant"])

    assert deleted == 8
    assert {
        row[0] for row in conn.execute("SELECT source FROM source_categories")
    } == {"Unrelated"}
    assert {
        row[0] for row in conn.execute("SELECT source FROM user_source_categories")
    } == {"Unrelated"}
    assert {
        row[0] for row in conn.execute("SELECT alias_source FROM source_aliases")
    } == {"Unrelated Alias"}
    assert {
        row[0] for row in conn.execute("SELECT alias_source FROM user_source_aliases")
    } == {"User Unrelated"}


def test_delete_source_metadata_requires_bootstrap_before_caller_transaction():
    """A missing-table bootstrap cannot commit a transaction owned by the caller."""
    conn = _make_conn()
    conn.execute(
        "INSERT INTO articles (id, title, source, feed_source, origin_source, timestamp) "
        "VALUES (303, 'pending', 'Pending Feed', 'Pending Feed', '', 1)"
    )

    with pytest.raises(RuntimeError, match="bootstrap source metadata tables"):
        sc.delete_source_metadata(conn, ["Pending Feed"])

    assert conn.in_transaction
    assert conn.execute("SELECT 1 FROM articles WHERE id = 303").fetchone() is not None
    conn.rollback()
    assert conn.execute("SELECT 1 FROM articles WHERE id = 303").fetchone() is None


def test_deleted_unknown_source_is_rediscovered_without_old_settings():
    conn = _make_conn()
    sc.init_source_categories(conn)
    conn.execute(
        "INSERT INTO source_categories (source, category, label, status) "
        "VALUES ('Fresh Feed', 'Biz', 'Old Custom Label', 'manual')"
    )
    conn.commit()

    sc.delete_source_metadata(conn, ["Fresh Feed"])
    _add_article(conn, 202, "Fresh Feed")
    sc.ensure_article_sources(conn)

    row = conn.execute(
        "SELECT category, label, status, reason "
        "FROM source_categories WHERE source = 'Fresh Feed'"
    ).fetchone()
    assert tuple(row) == ("Uncategorized", "Fresh Feed", "pending", "discovered")


def test_maintain_discovers_and_cleans(monkeypatch):
    conn = _make_conn()
    sc.init_source_categories(conn)
    _add_article(conn, 1, "来源A")

    # Force bypasses the throttle so the pass runs immediately.
    result = sc.maintain_source_categories(conn, force=True)
    assert result["ran"] is True
    assert result["discovered"] >= 1
    row = conn.execute(
        "SELECT source FROM source_categories WHERE source = '来源A'"
    ).fetchone()
    assert row is not None


def test_maintain_is_throttled(monkeypatch):
    conn = _make_conn()
    sc.init_source_categories(conn)

    # Reset throttle clock so the first non-forced call is allowed.
    monkeypatch.setattr(sc, "_maintenance_last_run", 0.0)

    ensure_calls = []
    monkeypatch.setattr(sc, "ensure_article_sources",
                        lambda c: ensure_calls.append(1) or 0)
    monkeypatch.setattr(sc, "cleanup_stale_source_categories", lambda c: 0)

    first = sc.maintain_source_categories(conn)
    second = sc.maintain_source_categories(conn)

    assert first["ran"] is True
    assert second["ran"] is False  # throttled within the window
    assert ensure_calls == []


def test_cleanup_only_removes_stale_automatic_metadata():
    """Cleanup must not discard explicit metadata merely because its source is quiet.

    This catches a cleanup regression that deletes manual/classified source settings or
    aliases whenever they have no current articles. Only stale pending, failed, and
    review category records plus aliases whose category target is gone may be removed.
    """
    conn = _make_conn()
    sc.init_source_categories(conn)
    _add_article(conn, 1, "global-live-pending")
    _add_article(conn, 2, "user-live-pending")

    conn.executemany(
        "INSERT INTO source_categories (source, category, label, status) VALUES (?, 'Info', '', ?)",
        [
            ("global-manual", "manual"),
            ("global-classified", "classified"),
            ("global-pending-stale", "pending"),
            ("global-failed-stale", "failed"),
            ("global-review-stale", "review"),
            ("global-live-pending", "pending"),
            ("user-manual", "manual"),
            ("user-classified", "classified"),
            ("user-pending-stale", "pending"),
            ("user-failed-stale", "failed"),
            ("user-live-pending", "pending"),
        ],
    )
    conn.executemany(
        "INSERT INTO user_source_categories (user_id, source, category, label, status) "
        "VALUES (7, ?, 'Info', '', ?)",
        [
            ("user-manual", "manual"),
            ("user-classified", "classified"),
            ("user-pending-stale", "pending"),
            ("user-failed-stale", "failed"),
            ("user-live-pending", "pending"),
        ],
    )
    conn.executemany(
        "INSERT INTO source_aliases (alias_source, target_source) VALUES (?, ?)",
        [
            ("global-manual-alias", "global-manual"),
            ("global-classified-alias", "global-classified"),
            ("global-dangling-alias", "missing-global-target"),
        ],
    )
    conn.executemany(
        "INSERT INTO user_source_aliases (user_id, alias_source, target_source) VALUES (7, ?, ?)",
        [
            ("user-manual-alias", "user-manual"),
            ("user-classified-alias", "user-classified"),
            ("user-dangling-alias", "missing-user-target"),
        ],
    )
    conn.commit()

    sc.cleanup_stale_source_categories(conn)

    global_categories = {
        row[0] for row in conn.execute(
            "SELECT source FROM source_categories WHERE source LIKE 'global-%'"
        )
    }
    user_categories = {
        row[0] for row in conn.execute(
            "SELECT source FROM user_source_categories WHERE user_id = 7"
        )
    }
    global_aliases = {
        row[0] for row in conn.execute("SELECT alias_source FROM source_aliases")
    }
    user_aliases = {
        row[0] for row in conn.execute(
            "SELECT alias_source FROM user_source_aliases WHERE user_id = 7"
        )
    }

    assert global_categories == {
        "global-manual", "global-classified", "global-live-pending"
    }
    assert user_categories == {
        "user-manual", "user-classified", "user-live-pending"
    }
    assert {"global-manual-alias", "global-classified-alias"} <= global_aliases
    assert "global-dangling-alias" not in global_aliases
    assert {"user-manual-alias", "user-classified-alias"} <= user_aliases
    assert "user-dangling-alias" not in user_aliases


def test_cleanup_preserves_user_alias_only_for_same_user_private_target():
    conn = _make_conn()
    sc.init_source_categories(conn)
    conn.executemany(
        "INSERT INTO user_source_categories "
        "(user_id, source, category, label, status) VALUES (?, ?, 'Info', '', 'manual')",
        [
            (7, "same-user-private"),
            (8, "other-user-private"),
        ],
    )
    conn.executemany(
        "INSERT INTO user_source_aliases (user_id, alias_source, target_source) "
        "VALUES (7, ?, ?)",
        [
            ("same-user-alias", "same-user-private"),
            ("other-user-alias", "other-user-private"),
            ("missing-alias", "nowhere"),
        ],
    )
    conn.commit()

    sc.cleanup_stale_source_categories(conn)

    aliases = {
        row[0]
        for row in conn.execute(
            "SELECT alias_source FROM user_source_aliases WHERE user_id = 7"
        )
    }
    assert aliases == {"same-user-alias"}


def test_refresh_server_lets_post_fetch_maintenance_be_throttled():
    # A manual/periodic refresh's post-fetch maintenance call no longer forces past
    # the throttle — back-to-back refreshes skip the two full-table scans
    # (source discovery, stale cleanup) when the last run was recent. New/stale
    # sources are still caught by whichever refresh lands after the throttle
    # window (60s) expires.
    source = (ROOT / "refresh_server.py").read_text(encoding="utf-8")
    assert "maintain_source_categories(conn, force=False)" in source
    assert "maintain_source_categories(conn, force=True)" not in source


def test_dirty_generation_detects_insert_after_idle_maintenance():
    conn = _make_conn()
    sc.init_source_categories(conn)
    assert sc.maintain_source_categories(conn)['ran']
    assert not sc.maintain_source_categories(conn)['ran']
    _add_article(conn, 1, 'later-source')
    assert sc.maintain_source_categories(conn)['ran']
    assert conn.execute("SELECT 1 FROM source_categories WHERE source='later-source'").fetchone()


def test_maintenance_skips_blank_article_sources_but_reconciles_old_metadata():
    conn = _make_conn()
    sc.init_source_categories(conn)
    assert sc.maintain_source_categories(conn)["ran"]
    with conn:
        conn.executemany(
            "INSERT INTO articles(id, group_source, feed_source, source) VALUES (?, ?, ?, ?)",
            [(1, " ", "hidden", ""), (2, "", "  ", " "), (3, "", "", "\t"), (4, "   ", "", "")],
        )
        conn.execute("INSERT OR REPLACE INTO articles(id, source) VALUES (1, 'named')")
        conn.execute(
            "INSERT INTO source_categories(source, status) VALUES (' ', 'pending'), ('  ', 'manual'), ('   ', 'pending')"
        )
        conn.execute("INSERT INTO user_source_categories(user_id, source, status) VALUES (1, '  ', 'pending')")

    assert {row[0] for row in conn.execute("SELECT source FROM source_maintenance_pending")} == {"\t", "named"}
    assert sc.maintain_source_categories(conn)["discovered"] == 2
    assert sc.maintain_source_categories(conn, force=True)["deleted"] == 2
    assert dict(conn.execute("SELECT source, status FROM source_categories")) == {
        "  ": "manual", "   ": "pending", "\t": "pending", "named": "pending",
    }
    assert not conn.execute("SELECT 1 FROM user_source_categories").fetchone()


def test_maintenance_skips_until_articles_table_exists():
    conn = sqlite3.connect(":memory:")
    sc.init_source_categories(conn)
    assert sc.maintain_source_categories(conn, force=True) == {
        "ran": False, "discovered": 0, "deleted": 0,
    }
    conn.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, source TEXT)")
    sc.init_source_categories(conn)
    conn.execute("INSERT INTO articles(id, source) VALUES (1, 'first-source')")
    conn.commit()
    assert sc.maintain_source_categories(conn)["discovered"] == 1


@pytest.mark.parametrize("recursive_triggers", [0, 1])
def test_replace_queues_previous_effective_sources(recursive_triggers):
    conn = _make_conn()
    conn.execute(f"PRAGMA recursive_triggers={recursive_triggers}")
    sc.init_source_categories(conn)
    _add_article(conn, 1, "old-pending")
    _add_article(conn, 2, "old-manual")
    sc.maintain_source_categories(conn)
    conn.execute("UPDATE source_categories SET status='manual' WHERE source='old-manual'")
    conn.commit()
    sc.maintain_source_categories(conn)
    reconciled = conn.execute("SELECT reconciled_at FROM source_maintenance_state").fetchone()[0]

    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO articles(id, group_source, feed_source, source) VALUES (?, ?, ?, ?)",
            [(1, "new-group", "new-feed", "new-source"), (2, "", "new-feed", "new-source")],
        )
    assert sc.maintain_source_categories(conn) == {"ran": True, "discovered": 2, "deleted": 1}
    assert conn.execute("SELECT reconciled_at FROM source_maintenance_state").fetchone()[0] == reconciled
    assert dict(conn.execute("SELECT source, status FROM source_categories")) == {
        "old-manual": "manual",
        "new-group": "pending",
        "new-feed": "pending",
    }
    assert not sc.maintain_source_categories(conn)["ran"]


def test_cleanup_keeps_exact_fallback_and_whitespace_semantics():
    conn = _make_conn()
    conn.execute("ALTER TABLE articles ADD COLUMN group_source TEXT")
    sc.init_source_categories(conn)
    conn.executemany(
        "INSERT INTO articles(id,group_source,feed_source,source) VALUES (?,?,?,?)",
        [(1,None,'feed','fallback'), (2,'','', 'fallback'), (3,'  ','hidden','fallback'), (4,'group','other','fallback')],
    )
    conn.executemany(
        "INSERT INTO source_categories(source,status) VALUES (?, 'pending')",
        [(value,) for value in ('feed','fallback','  ','group','hidden','other')],
    )
    conn.commit()
    sc.cleanup_stale_source_categories(conn)
    live = {r[0] for r in conn.execute('SELECT source FROM source_categories')}
    assert live == {'feed','fallback','  ','group'}


def test_empty_backfill_does_not_run_discovery_or_cleanup(tmp_path, monkeypatch):
    import fetcher
    import web_server
    path = tmp_path / 'news.db'
    monkeypatch.setattr(fetcher, 'DB_FILE', path)
    monkeypatch.setattr(web_server, 'NEWS_DB', str(path))
    fetcher.init_db().close()
    monkeypatch.setattr(web_server, 'ensure_article_sources', lambda *a: pytest.fail('empty discovery'))
    monkeypatch.setattr(web_server, 'cleanup_stale_source_categories', lambda *a: pytest.fail('empty cleanup'))
    assert web_server._redetect_article_sources_work(100, 10, False, pending_only=True)['checked'] == 0


def test_idle_identity_loop_skips_article_scan_and_wakes_for_new_articles(tmp_path,monkeypatch):
    import fetcher
    import web_server
    path=tmp_path/'news.db'
    monkeypatch.setattr(fetcher,'DB_FILE',path)
    monkeypatch.setattr(web_server,'NEWS_DB',str(path))
    monkeypatch.setattr(web_server,'_source_identity_idle',None)
    conn=fetcher.init_db()
    conn.close()
    assert web_server._redetect_article_sources_work(100,0,False,pending_only=True)['checked']==0
    real_connect=web_server.sqlite3.connect
    statements=[]
    def traced(*args,**kwargs):
        db=real_connect(*args,**kwargs)
        db.set_trace_callback(statements.append)
        return db
    monkeypatch.setattr(web_server.sqlite3,'connect',traced)
    assert web_server._redetect_article_sources_work(100,0,False,pending_only=True)['checked']==0
    assert not any('SELECT id, title' in statement or 'SELECT MIN(source_detection' in statement for statement in statements)
    with real_connect(path) as conn:
        conn.execute("INSERT INTO articles(id,title,source,feed_source,group_source,body_html) VALUES(1,'new','feed','feed','feed','<p>via 路透社</p>')")
    assert web_server._redetect_article_sources_work(100,0,False,pending_only=True)['checked']==1


def test_maintenance_trigger_upgrade_preserves_state_and_replaces_old_definition():
    conn=_make_conn()
    sc.init_source_categories(conn)
    conn.execute('UPDATE source_maintenance_state SET schema_version=4, maintained=17')
    conn.execute('DROP TRIGGER source_dirty_before_insert')
    conn.execute('DROP TRIGGER source_dirty_update')
    conn.execute('CREATE TRIGGER source_dirty_update AFTER UPDATE OF source ON articles BEGIN SELECT 1; END')
    sc._ensure_maintenance_state(conn)
    row=conn.execute('SELECT maintained,schema_version FROM source_maintenance_state').fetchone()
    assert tuple(row)==(17,5)
    sql=conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='source_dirty_update'").fetchone()[0]
    assert 'source_detection_last_attempt_at' in sql
    assert 'WHERE TRIM(COALESCE(' in sql
    conn.commit()
    _add_article(conn,1,'source')
    before=conn.execute('SELECT generation FROM source_maintenance_state').fetchone()[0]
    conn.execute('UPDATE articles SET source_detection_last_attempt_at=123 WHERE id=1')
    assert conn.execute('SELECT generation FROM source_maintenance_state').fetchone()[0] == before+1


def test_maintenance_lock_coordinates_an_independent_process(tmp_path):
    import subprocess
    import sys
    path=tmp_path/'shared.db'
    conn=sqlite3.connect(path)
    conn.row_factory=sqlite3.Row
    conn.execute('CREATE TABLE articles(id INTEGER PRIMARY KEY,source TEXT,timestamp INTEGER)')
    sc.init_source_categories(conn)
    program="import sqlite3,sys,source_categories as sc; c=sqlite3.connect(sys.argv[1]); c.row_factory=sqlite3.Row; print(sc.maintain_source_categories(c)['ran']); c.close()"
    try:
        with sc.source_maintenance_guard(conn) as acquired:
            assert acquired
            result=subprocess.run([sys.executable,'-c',program,str(path)],capture_output=True,text=True,timeout=5)
            assert result.returncode==0, result.stderr
            assert result.stdout.strip()=='False'
        result=subprocess.run([sys.executable,'-c',program,str(path)],capture_output=True,text=True,timeout=5)
        assert result.returncode==0, result.stderr
        assert result.stdout.strip()=='True'
    finally:
        conn.close()


def test_dirty_source_retry_keeps_generation_and_handles_alias_changes(monkeypatch):
    conn = _make_conn()
    sc.init_source_categories(conn)
    sc.maintain_source_categories(conn)
    _add_article(conn, 1, 'before')
    before = conn.execute("SELECT maintained FROM source_maintenance_state").fetchone()[0]
    with monkeypatch.context() as scoped:
        def fail(_):
            raise RuntimeError("interrupted")
        scoped.setattr(sc, "_cleanup_dangling_aliases", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            sc.maintain_source_categories(conn)
    assert conn.execute("SELECT maintained FROM source_maintenance_state").fetchone()[0] == before
    assert conn.execute("SELECT 1 FROM source_maintenance_pending WHERE source='before'").fetchone()
    assert sc.maintain_source_categories(conn)["discovered"] == 1
    conn.execute("INSERT INTO source_aliases(alias_source,target_source) VALUES('before','after')")
    conn.commit()
    assert sc.maintain_source_categories(conn)["discovered"] == 1
    assert conn.execute("SELECT group_source FROM articles").fetchone()[0] == "after"
    assert not conn.execute("SELECT 1 FROM source_categories WHERE source='before'").fetchone()
    assert not sc.maintain_source_categories(conn)["ran"]


@pytest.mark.parametrize("count", [3, 4, 6, 7, 101])
def test_upgrade_distributes_weights_once_in_existing_sort_order(count):
    conn = _make_conn()
    conn.execute("CREATE TABLE source_category_definitions (category TEXT PRIMARY KEY, label TEXT, "
                 "sort_order INTEGER, enabled INTEGER, is_system INTEGER, updated_at TEXT)")
    conn.executemany("INSERT INTO source_category_definitions VALUES (?, ?, ?, 1, 0, '')",
                     [(str(i), str(i), count-i) for i in range(count)])
    conn.execute("INSERT INTO source_category_definitions VALUES ('Disabled','关闭',0,0,0,'')")
    conn.execute("INSERT INTO source_category_definitions VALUES ('Uncategorized','待分类',0,1,1,'')")
    sc.init_source_categories(conn)
    rows = sc.category_definitions(conn, True)
    assert all(row['digest_weight'] == 0 for row in rows if not row['enabled'] or row['is_system'])
    weights = [row['digest_weight'] for row in rows if row['enabled'] and not row['is_system']]
    assert sum(weights) == 100 and max(weights)-min(weights) <= 1
    assert weights == sorted(weights, reverse=True)
    conn.execute("UPDATE source_category_definitions SET digest_weight=CASE WHEN category='0' THEN 100 ELSE 0 END")
    sc.init_source_categories(conn)
    assert {row['category']:row['digest_weight'] for row in sc.category_definitions(conn)}['0'] == 100


def test_invalid_migration_rolls_back_full_template():
    conn = _make_conn()
    sc.init_source_categories(conn)
    original = sc.category_definitions(conn, True)
    rows = [dict(row) for row in original if not row['is_system']]
    rows[0].update(label='已改名', digest_weight=100)
    rows[1].update(enabled=False, migration_target='Missing')
    with pytest.raises(ValueError, match='迁移目标'):
        sc.save_category_template(conn, rows)
    assert sc.category_definitions(conn, True) == original
