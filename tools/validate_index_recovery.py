#!/usr/bin/env python3
"""Independent index evidence for previously restricted publishers.

Never contacts publisher hosts. Counts are INDEX_DISCOVERED, never CONFIRMED.
A single sequential provider queue stops on rate limiting or access failure.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from fats_news.discovery.alternative_sources import lookup_index
from fats_news.discovery.publisher_catalog import catalog_key
from tools.validate_publishers import load_queue, select_queue, baseline_empty_queue

STOP = {'index_rate_limited', 'index_policy_blocked', 'index_unavailable',
        'index_http_error', 'index_resource_limit'}
SCHEMA = """CREATE TABLE IF NOT EXISTS index_validation (
    publisher TEXT NOT NULL, hours INTEGER NOT NULL, checked_at TEXT NOT NULL,
    status TEXT NOT NULL, index_discovered INTEGER NOT NULL, capped INTEGER NOT NULL,
    http_requests INTEGER NOT NULL, duration_ms REAL NOT NULL,
    PRIMARY KEY (publisher,hours)
)"""


async def run(queue, db, hours, *, pause=15, limit=None, lookup=lookup_index, sleep=asyncio.sleep):
    done = {r[0] for r in db.execute('SELECT publisher FROM index_validation WHERE hours=?', (hours,))}
    pending = [url for url in queue if catalog_key(url) not in done]
    if limit is not None:
        pending = pending[:limit]
    for i, url in enumerate(pending):
        if i:
            await sleep(pause)
        result = await lookup(url, hours, now=datetime.now(timezone.utc))
        row = (catalog_key(url), hours, result.checked_at.isoformat(),
               result.status, result.matched_count, int(result.capped),
               result.metrics.http_requests, result.metrics.duration_ms)
        db.execute('INSERT INTO index_validation VALUES (?,?,?,?,?,?,?,?)', row)
        db.commit()
        print(f'{row[0]} | {row[3]} | {row[4]} INDEX_DISCOVERED', flush=True)
        if result.status in STOP:
            print('Index provider unavailable or limited; remaining queue left unattempted.', flush=True)
            break


def summarize(queue, db, hours):
    keys = {catalog_key(url) for url in queue}
    rows = [r for r in db.execute('SELECT publisher,status,index_discovered,capped,http_requests FROM index_validation WHERE hours=?', (hours,)) if r[0] in keys]
    counts = {}
    for row in rows:
        counts[row[1]] = counts.get(row[1], 0) + 1
    return {'candidate_publishers': len(keys), 'attempted_publishers': len(rows),
            'remaining': len(keys)-len(rows), 'publishers_with_index_candidates': sum(r[2]>0 for r in rows),
            'index_discovered_sum': sum(r[2] for r in rows), 'capped_publishers': sum(r[3] for r in rows),
            'http_requests': sum(r[4] for r in rows), 'statuses': counts,
            'publisher_requests': 0, 'confirmed_publication_count': 0,
            'coverage': 'unverified', 'date_semantics': 'index seen time, not publication time'}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--catalog', type=Path, required=True)
    p.add_argument('--baseline-journal', type=Path, required=True)
    p.add_argument('--journal', type=Path, required=True)
    p.add_argument('--site', action='append', default=[])
    p.add_argument('--hours', type=int, default=24)
    p.add_argument('--pause', type=int, default=15)
    p.add_argument('--limit', type=int)
    p.add_argument('--confirm-authorized', action='store_true', help='Confirm permitted independent index access')
    p.add_argument('--summary-only', action='store_true')
    args = p.parse_args(argv)
    if not 1 <= args.hours <= 720 or args.pause < 15 or (args.limit is not None and args.limit < 1):
        p.error('Invalid index validation limits')
    if not args.summary_only and not args.confirm_authorized:
        p.error('Confirm independent index access')
    if args.journal.resolve() == args.baseline_journal.resolve():
        p.error('Index and direct validation journals must be separate')
    try:
        queue = baseline_empty_queue(select_queue(load_queue(args.catalog), args.site),
                                     args.baseline_journal, args.hours, group='index')
        args.journal.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(args.journal) as db:
            db.execute(SCHEMA)
            db.commit()
            if not args.summary_only:
                asyncio.run(run(queue, db, args.hours, pause=args.pause, limit=args.limit))
            print(json.dumps(summarize(queue, db, args.hours), indent=2))
    except (ValueError, OSError, sqlite3.Error) as exc:
        p.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
