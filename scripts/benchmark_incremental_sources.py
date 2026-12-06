"""Compare source maintenance in two local checkouts using the same synthetic database.

Run with the application's Python environment:
    python scripts/benchmark_incremental_sources.py --baseline /path/to/prior/checkout
"""

import argparse
import importlib.util
import json
import math
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import source_categories


def timed(fn):
    start = time.perf_counter()
    fn()
    return (time.perf_counter() - start) * 1000


def seed_database(path, baseline, count):
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, timestamp INTEGER, "
                     "source TEXT, feed_source TEXT, group_source TEXT, body_html TEXT)")
        baseline.init_source_categories(conn)
        def rows():
            body = 'x' * 1500
            for article_id in range(1, count + 1):
                source = f's{article_id % 64}'
                yield article_id, article_id, source, source, source, body

        conn.executemany(
            "INSERT INTO articles(id, title, timestamp, source, feed_source, group_source, body_html) "
            "VALUES (?, 'Synthetic', ?, ?, ?, ?, ?)",
            rows(),
        )
        conn.commit()
        baseline.maintain_source_categories(conn, force=True)
    finally:
        conn.close()


def run_variant(path, module, count, cycles):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    timings = {key: [] for key in ('idle', 'insert_five', 'maintain_five', 'reconcile')}
    before = path.stat().st_size
    try:
        migration_ms = timed(lambda: module.init_source_categories(conn))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        growth = path.stat().st_size - before
        module.maintain_source_categories(conn, force=True)
        for cycle in range(cycles):
            timings['idle'].append(timed(lambda: module.maintain_source_categories(conn)))
            source = f'new-{cycle}'
            def insert_batch():
                with conn:
                    conn.executemany("INSERT INTO articles(id,source,feed_source,group_source) VALUES(?,?,?,?)",
                                     [(count + 5 * cycle + n, source, source, source) for n in range(1, 6)])
            timings['insert_five'].append(timed(insert_batch))
            timings['maintain_five'].append(timed(lambda: module.maintain_source_categories(conn)))
            assert conn.execute("SELECT count(*) FROM source_categories WHERE source=?", (source,)).fetchone()[0] == 1
            timings['reconcile'].append(timed(lambda: module.maintain_source_categories(conn, force=True)))
        plan = [r[3] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM articles WHERE "
            "COALESCE(NULLIF(group_source,''),NULLIF(feed_source,''),source)=? LIMIT 1", ('s1',),
        )]
        return {
            'migration_ms': round(migration_ms, 2), 'database_growth_bytes': growth, 'lookup_plan': plan,
            'milliseconds': {k: {'p50': round(statistics.median(v), 2),
                                 'p95': round(sorted(v)[math.ceil(.95 * len(v)) - 1], 2)}
                             for k, v in timings.items()},
        }
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--rows', type=int, default=136554)
    parser.add_argument('--cycles', type=int, default=10)
    args = parser.parse_args()
    if min(args.rows, args.cycles) < 1:
        parser.error('rows and cycles must be positive')
    spec = importlib.util.spec_from_file_location('baseline_sources', args.baseline / 'source_categories.py')
    baseline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(baseline)
    report = {'rows': args.rows, 'cycles': args.cycles, 'sqlite': sqlite3.sqlite_version}
    with tempfile.TemporaryDirectory() as tmp:
        seed = Path(tmp) / 'seed.db'
        seed_database(seed, baseline, args.rows)
        for name, module in [('baseline', baseline), ('candidate', source_categories)]:
            path = Path(tmp) / (name + '.db')
            shutil.copyfile(seed, path)
            report[name] = run_variant(path, module, args.rows, args.cycles)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
