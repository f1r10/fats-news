#!/usr/bin/env python3
"""Bounded, resumable real-site validation; no article URLs/content retained.

A successful row means recent confirmed URLs were observed in a bounded scan,
not full publisher coverage. No blocked publisher is automatically retried.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

from fats_news.discovery.publisher_catalog import catalog_key, load_catalog


SCHEMA = '''CREATE TABLE IF NOT EXISTS validations (
    publisher TEXT NOT NULL, hours INTEGER NOT NULL, checked_at TEXT NOT NULL,
    status TEXT NOT NULL, mode TEXT NOT NULL, confirmed INTEGER NOT NULL,
    unknown_date INTEGER NOT NULL, incomplete INTEGER NOT NULL, coverage TEXT NOT NULL,
    duration_ms REAL NOT NULL, http_requests INTEGER NOT NULL, downloaded_bytes INTEGER NOT NULL,
    brain_saved INTEGER NOT NULL, warning_count INTEGER NOT NULL,
    PRIMARY KEY (publisher, hours)
)'''


def load_queue(path):
    sites = load_catalog(path)
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    values = payload.get('queue')
    if not isinstance(values, list) or not values:
        raise ValueError('Catalog has no validation queue')
    found = {}
    for value in values:
        key = catalog_key(value)
        if value not in sites or key in found:
            raise ValueError('Catalog queue contains duplicate or unknown publishers')
        found[key] = value
    return list(found.values())


def select_queue(queue, sites):
    if not sites:
        return queue
    by_key = {catalog_key(url): url for url in queue}
    found = {}
    for value in sites:
        key = catalog_key(value if '://' in value else 'https://' + value)
        if key not in by_key:
            raise ValueError(f'Publisher is not in this catalog: {key}')
        found[key] = by_key[key]
    return list(found.values())


ACCESS_STATUSES = frozenset({
    'access_challenge', 'access_denied', 'robots_unavailable_or_restricted',
    'browser_access_restricted', 'browser_policy_blocked', 'rate_limited',
})
RETEST_STATUSES = frozenset({
    'extraction_failure', 'resource_limit', 'source_limit', 'pagination_incomplete',
    'provisional_results', 'unknown_dates', 'no_recent_observed', 'timeout',
    'server_unavailable', 'browser_no_confirmed', 'browser_resource_limit',
})


def baseline_empty_queue(queue, path, hours, *, group):
    """Select zero-result sites from a read-only prior validation journal."""
    statuses = ACCESS_STATUSES if group == 'index' else RETEST_STATUSES
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        rows = db.execute('SELECT publisher,status FROM validations WHERE hours=? AND confirmed=0', (hours,))
        selected = {publisher for publisher, status in rows if status in statuses}
    return [url for url in queue if catalog_key(url) in selected]


def compare_journal(db, baseline_path, queue, hours):
    """Compare aggregate observations for matched publishers, not URL recall."""
    keys = {catalog_key(url) for url in queue}
    sql = ('SELECT publisher,checked_at,status,confirmed,unknown_date,duration_ms,'
           'http_requests,downloaded_bytes,brain_saved FROM validations WHERE hours=?')
    path = Path(baseline_path).resolve()
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as baseline:
        old = {r[0]: r for r in baseline.execute(sql, (hours,)) if r[0] in keys}
    current = {r[0]: r for r in db.execute(sql, (hours,)) if r[0] in keys}
    pairs = [(old[k], current[k]) for k in sorted(old.keys() & current.keys())]
    details = []
    for before, after in pairs:
        details.append({'publisher': before[0], 'baseline_checked_at': before[1],
                        'current_checked_at': after[1], 'baseline_status': before[2],
                        'current_status': after[2], 'baseline_confirmed': before[3],
                        'current_confirmed': after[3], 'baseline_ms': round(before[5], 2),
                        'current_ms': round(after[5], 2), 'baseline_requests': before[6],
                        'current_requests': after[6], 'baseline_brain_saved': bool(before[8]),
                        'current_brain_saved': bool(after[8])})
    speeds = [before[5] / after[5] for before, after in pairs if before[5] > 0 and after[5] > 0]
    return {'paired_publishers': len(pairs),
            'newly_returning_news': sum(before[3] == 0 and after[3] > 0 for before, after in pairs),
            'no_longer_returning_news': sum(before[3] > 0 and after[3] == 0 for before, after in pairs),
            'baseline_resource_limits': sum(before[2] == 'resource_limit' for before, _ in pairs),
            'current_resource_limits': sum(after[2] == 'resource_limit' for _, after in pairs),
            'baseline_requests': sum(before[6] for before, _ in pairs),
            'current_requests': sum(after[6] for _, after in pairs),
            'median_observed_speedup': round(statistics.median(speeds), 3) if speeds else None,
            'recall_measured': False,
            'caveat': 'Different scan times and publisher states: counts and timing are observational, not recall or causal proof.',
            'publishers': details}


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute(SCHEMA)
    db.executescript('''CREATE TABLE IF NOT EXISTS benchmark_runs (
        run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, commit_sha TEXT,
        catalog_sha256 TEXT NOT NULL, settings_json TEXT NOT NULL, finished_at TEXT);
        CREATE TABLE IF NOT EXISTS validation_history (
        run_id TEXT NOT NULL, publisher TEXT NOT NULL, hours INTEGER NOT NULL,
        row_json TEXT NOT NULL, PRIMARY KEY(run_id,publisher,hours));''')
    # Additive migration; historical rows remain explicitly unclassified.
    columns={row[1] for row in db.execute("PRAGMA table_info(validations)")}
    if "observation_outcome" not in columns:
        db.execute("ALTER TABLE validations ADD COLUMN observation_outcome TEXT")
    if "observation_reasons" not in columns:
        db.execute("ALTER TABLE validations ADD COLUMN observation_reasons TEXT")
    db.commit()
    return db


def reduce_report(url, hours, payload):
    r = payload['report']
    m = r['metrics']
    return (catalog_key(url), hours, r['checked_at'], r['status'], r['mode'],
            sum(a.get('date_status') == 'CONFIRMED' for a in r['articles']),
            sum(a.get('date_status') == 'UNKNOWN_DATE' for a in r['articles']),
            int(r['incomplete']), r['coverage_status'], float(m['duration_ms']),
            int(m['http_requests']), int(m['downloaded_bytes']),
            int(payload.get('brain_saved', False)), len(r.get('errors', [])),
            r.get('observation_outcome') or ('news_found' if any(a.get('date_status')=='CONFIRMED' for a in r['articles']) else 'unknown_incomplete'),
            json.dumps(r.get('observation_reasons',[r['status']])))


def failure_row(url, hours, status, elapsed):
    return (catalog_key(url), hours, datetime.now(timezone.utc).isoformat(), status,
            'UNKNOWN', 0, 0, 1, 'unverified', elapsed * 1000, 0, 0, 0, 1,
            'unknown_incomplete',json.dumps([status]))


def publication_values(article):
    values = (article.get('metadata') or {}).get('publication_raw', [])
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    return [v.strip() for v in values[:16] if isinstance(v, str) and 0 < len(v.strip()) <= 256]


def publication_shape(value):
    """No literal article text, timestamp digits, URLs or timezone values."""
    if not any(ch.isdecimal() for ch in value):
        return 'no_digits'
    value = ' '.join(value.split())
    tokens = []
    for ch in value[:96]:
        if ch.isdecimal():
            tokens.append('0')
        elif ch.isalpha():
            tokens.append('A')
        elif ch in ' -/:.,+|()':
            tokens.append(ch)
        else:
            tokens.append('?')
    return ''.join(tokens)


def unknown_date_reason(article):
    """Classify available transient publication evidence; no raw values retained."""
    import re
    from fats_news.parsers.dates import parse_publication_date, parse_display_timestamp
    from fats_news.parsers.html_publication import local_timestamp
    metadata = article.get('metadata') or {}
    if metadata.get('publication_conflict'):
        return 'conflicting_publication_evidence'
    values = publication_values(article)
    if any((local_timestamp(v) is not None or parse_display_timestamp(v) is not None)
           and parse_publication_date(v) is None for v in values):
        return 'local_clock_without_resolved_timezone'
    if values and all(re.fullmatch(r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})", v) for v in values):
        return 'date_only_publication_field'
    if values:
        return 'unresolved_publication_field'
    return 'no_parseable_publication_evidence'


def write_diagnostics(directory, url, hours, payload):
    """Optional bounded local diagnostic evidence; no article lists or bodies."""
    report = payload['report']
    counts = {}
    unknown_reasons = {}
    unknown_shapes = {}
    for article in report.get('articles', []):
        status = article.get('date_status', 'UNKNOWN_DATE')
        counts[status] = counts.get(status, 0) + 1
        if status == 'UNKNOWN_DATE':
            reason = unknown_date_reason(article)
            unknown_reasons[reason] = unknown_reasons.get(reason, 0) + 1
            for shape in set(publication_shape(v) for v in publication_values(article)):
                if shape in unknown_shapes or len(unknown_shapes) < 32:
                    unknown_shapes[shape] = unknown_shapes.get(shape, 0) + 1
    browser = payload.get('browser') or {}
    trace = report.get('source_trace', [])
    data = {
        'publisher': catalog_key(url), 'target_url': report.get('target_url', url),
        'hours': hours, 'checked_at': report.get('checked_at'), 'status': report.get('status'),
        'counts': counts, 'unknown_date_reasons': unknown_reasons,
        'unknown_date_shapes': unknown_shapes,
        'metrics': report.get('metrics', {}),
        'diagnostic_counts': report.get('diagnostic_counts', {}),
        'warnings': [str(value)[:1000] for value in report.get('errors', [])[:40]],
        'sources': trace[:60], 'source_trace_truncated': len(trace) > 60,
        'external_source_hints': report.get('external_source_hints', [])[:32],
        'browser': {key: browser.get(key) for key in ('attempted','status','route','unverified_candidates')},
    }
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f'{catalog_key(url)}.{hours}h.json'
    fd, name = tempfile.mkstemp(prefix='.diagnostic-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(name, destination)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def scan_one(url, args):
    started = time.monotonic()
    command = [sys.executable, '-m', 'fats_news.main', url, '--time', str(args.hours), '--json',
               '--max-requests', str(args.max_requests), '--max-bytes', str(args.max_bytes),
               '--max-source-documents', str(args.max_source_documents), '--max-seconds', str(args.max_seconds)]
    if getattr(args, 'no_browser', False):
        command.append('--no-browser')
    if not args.learn:
        command.append('--no-learn')
    env = os.environ.copy()
    env['FAST_NEWS_PUBLISHER_CATALOG'] = str(args.catalog.resolve())
    try:
        proc = subprocess.run(command, env=env, capture_output=True, timeout=args.max_seconds + 20)
        if proc.returncode != 0:
            return failure_row(url, args.hours, 'cli_failure', time.monotonic() - started)
        payload = json.loads(proc.stdout)
        row = reduce_report(url, args.hours, payload)
        if getattr(args, 'diagnostics_dir', None):
            try:
                write_diagnostics(args.diagnostics_dir, url, args.hours, payload)
            except OSError as exc:
                print(f'Diagnostic write failed for {catalog_key(url)}: {type(exc).__name__}', file=sys.stderr, flush=True)
        return row
    except subprocess.TimeoutExpired:
        return failure_row(url, args.hours, 'cli_timeout', time.monotonic() - started)
    except (ValueError, KeyError, TypeError, OSError):
        return failure_row(url, args.hours, 'cli_invalid_result', time.monotonic() - started)


def start_run(db, args, pending):
    import hashlib
    import uuid
    run_id=uuid.uuid4().hex
    try:
        sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=Path(__file__).resolve().parents[1],text=True,stderr=subprocess.DEVNULL).strip()
    except (OSError,subprocess.CalledProcessError):
        sha=None
    settings={key:getattr(args,key) for key in ('hours','workers','max_requests','max_bytes','max_source_documents','max_seconds','learn','no_browser')}
    settings['cache_mode']='eligible_learned' if args.learn and os.getenv('FAST_NEWS_DISABLE_SOURCE_CACHE')!='1' else 'disabled'
    settings['pending_publishers']=[catalog_key(url) for url in pending]
    settings['configuration_sha256']=hashlib.sha256(json.dumps({k:v for k,v in os.environ.items() if k.startswith('FAST_NEWS_')},sort_keys=True).encode()).hexdigest()
    db.execute('INSERT INTO benchmark_runs VALUES (?,?,?,?,?,NULL)',(run_id,datetime.now(timezone.utc).isoformat(),sha,hashlib.sha256(args.catalog.read_bytes()).hexdigest(),json.dumps(settings)))
    db.commit()
    return run_id


def record(db, row, run_id=None):
    if len(row)==14:
        row=(*row,None,None)
    with db:
        db.execute('INSERT OR REPLACE INTO validations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
        if run_id is not None:
            db.execute('INSERT INTO validation_history VALUES (?,?,?,?)',(run_id,row[0],row[1],json.dumps(row)))


def summary(db, queue, hours):
    keys = {catalog_key(url) for url in queue}
    rows = [r for r in db.execute('SELECT publisher,status,confirmed,unknown_date,incomplete,coverage,duration_ms,http_requests,brain_saved FROM validations WHERE hours=?', (hours,)) if r[0] in keys]
    counts = {}
    for row in rows:
        counts[row[1]] = counts.get(row[1], 0) + 1
    from collections import Counter
    outcomes=Counter()
    unknown_reasons=Counter()
    for publisher,confirmed,outcome,reasons,status in db.execute(
            "SELECT publisher,confirmed,observation_outcome,observation_reasons,status FROM validations WHERE hours=?",(hours,)):
        if publisher not in keys:
            continue
        outcome=outcome or ("news_found" if confirmed else "unknown_incomplete")
        outcomes[outcome]+=1
        if outcome=="unknown_incomplete":
            unknown_reasons.update(json.loads(reasons) if reasons else [status,"historical_window_unverified"])
    return {'observation_outcomes':dict(outcomes),'unknown_observation_reasons':dict(unknown_reasons),
            'candidate_publishers': len(keys), 'attempted_publishers': len(rows),
            'publishers_with_confirmed_urls': sum(r[2] > 0 for r in rows),
            'publishers_without_confirmed_urls': sum(r[2] == 0 for r in rows),
            'publishers_remaining': len(keys) - len(rows),
            'confirmed_url_count_sum': sum(r[2] for r in rows),
            'brain_saved_count': sum(r[8] for r in rows),
            'statuses': counts, 'all_publishers_returned_confirmed_urls': len(rows) == len(keys) and all(r[2] > 0 for r in rows),
            'complete_publisher_coverage_proven': False,
            'p50_ms': statistics.median([r[6] for r in rows]) if rows else None,
            'p95_ms': statistics.quantiles([r[6] for r in rows],n=20,method='inclusive')[18] if len(rows)>1 else (rows[0][6] if rows else None),
            'http_requests':sum(r[7] for r in rows),
            'incomplete_publishers':sum(r[4] for r in rows)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--catalog', type=Path, default=Path('data/publisher-catalog.json'))
    p.add_argument('--journal', type=Path, default=Path('data/publisher-validation.sqlite3'))
    p.add_argument('--site', action='append', default=[], help='Select an exact catalog publisher by domain or origin; repeat for multiple sites')
    p.add_argument('--baseline-journal', type=Path, help='Read-only prior validation journal for matched-site aggregate comparison')
    p.add_argument('--baseline-empty', action='store_true', help='Select previously zero-result sites with recoverable non-access statuses; requires --baseline-journal')
    p.add_argument('--hours', type=int, default=24)
    p.add_argument('--workers', type=int, default=3)
    p.add_argument('--limit', type=int, help='Number of previously unattempted publishers to scan')
    p.add_argument('--max-requests', type=int, default=100)
    p.add_argument('--max-bytes', type=int, default=32 * 1024 * 1024)
    p.add_argument('--max-source-documents', type=int, default=60)
    p.add_argument('--max-seconds', type=int, default=60)
    p.add_argument('--no-browser', action='store_true', help='Disable headless recovery during batch scans')
    p.add_argument('--retry-empty', action='store_true', help='Explicitly recheck previously attempted publishers with zero confirmed URLs')
    p.add_argument('--retry-status', action='append', default=[], help='Restrict --retry-empty to a previous status; repeat for multiple statuses')
    p.add_argument('--diagnostics-dir', type=Path, help='Optional local per-publisher source diagnostics (no article lists)')
    p.add_argument('--learn', action='store_true', help='Permit normal Brain learning for direct scans')
    p.add_argument('--confirm-authorized', action='store_true', help='Confirm you may access the queued publishers under their policies')
    p.add_argument('--summary-only', action='store_true', help='Show existing journal without network access')
    p.add_argument('--require-all', action='store_true', help='Exit 2 unless every candidate returned recent confirmed URLs')
    args = p.parse_args(argv)
    if not (1 <= args.hours <= 720 and 1 <= args.workers <= 8 and
            (args.limit is None or args.limit > 0) and min(args.max_requests,args.max_bytes,args.max_source_documents,args.max_seconds) > 0):
        p.error('Invalid validation limits')
    if args.baseline_empty and not args.baseline_journal:
        p.error('--baseline-empty requires --baseline-journal')
    if args.retry_status and not args.retry_empty:
        p.error('--retry-status requires --retry-empty')
    if not args.summary_only and not args.confirm_authorized:
        p.error('Review the catalog and confirm authorized access before live validation')
    try:
        queue = select_queue(load_queue(args.catalog), args.site)
        if args.baseline_journal:
            if args.baseline_journal.resolve() == args.journal.resolve():
                raise ValueError('Baseline and current journal must be different files')
            # Validate before performing any network work.
            with sqlite3.connect(args.baseline_journal.resolve().as_uri() + '?mode=ro', uri=True) as baseline:
                baseline.execute('SELECT publisher, hours, checked_at, status, confirmed, unknown_date, duration_ms, http_requests, downloaded_bytes, brain_saved FROM validations LIMIT 1')
        if args.baseline_empty:
            queue = baseline_empty_queue(queue, args.baseline_journal, args.hours, group='direct')
        db = connect(args.journal)
    except (OSError, ValueError, sqlite3.Error) as exc:
        p.error(str(exc))
    run_id=None
    try:
        done = {r[0] for r in db.execute('SELECT publisher FROM validations WHERE hours=?', (args.hours,))}
        empty = {r[0] for r in db.execute('SELECT publisher,status FROM validations WHERE hours=? AND confirmed=0', (args.hours,))
                 if not args.retry_status or r[1] in args.retry_status} if args.retry_empty else set()
        pending = [url for url in queue if catalog_key(url) not in done or catalog_key(url) in empty]
        if args.retry_empty:
            pending = [url for url in pending if catalog_key(url) in empty]
        if args.limit is not None:
            pending = pending[:args.limit]
        if not args.summary_only:
            run_id=start_run(db,args,pending)
            print(f'Run ID: {run_id}',flush=True)
            # Schedule at most one small group at a time; stop on interrupt
            # without silently submitting hundreds of further network jobs.
            print(f'Queued: {len(pending)}; already attempted: {len(done)}', flush=True)
            with ThreadPoolExecutor(max_workers=args.workers) as executor:
                for start in range(0, len(pending), args.workers):
                    futures = {executor.submit(scan_one, url, args): url for url in pending[start:start + args.workers]}
                    for future in as_completed(futures):
                        row = future.result()
                        record(db, row, run_id)
                        print(f'{row[0]} | {row[3]} | {row[5]} confirmed | {row[9]:.0f} ms | {row[10]} HTTP', flush=True)
        out = summary(db, queue, args.hours)
        if run_id:
            out['run_id']=run_id
        print(json.dumps(out, indent=2), flush=True)
        if args.baseline_journal:
            print(json.dumps({'comparison': compare_journal(db, args.baseline_journal, queue, args.hours)}, indent=2), flush=True)
        return 2 if args.require_all and not out['all_publishers_returned_confirmed_urls'] else 0
    finally:
        if run_id:
            with db:
                db.execute('UPDATE benchmark_runs SET finished_at=? WHERE run_id=?',(datetime.now(timezone.utc).isoformat(),run_id))
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
