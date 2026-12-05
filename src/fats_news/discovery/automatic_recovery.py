"""One bounded automatic fallback, with exact-origin strategy memory only.

No HTML, article URLs or publication dates are retained in Brain. A browser
result remains an incomplete snapshot, even when it contains confirmed news.
"""
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
from importlib.util import find_spec
import sqlite3
import time
import webbrowser
from urllib.parse import urlsplit

from fats_news.brain.store import BrainStore
from fats_news.brain.planner import ExecutionPlan
from fats_news.core.models import Article, DateStatus, DiscoveryReport, ScanMetrics, ScanMode
from fats_news.discovery.browser_recovery import may_render, render_page, target_url
from fats_news.discovery.canonical import canonical_root, canonical_redirect_allowed
from fats_news.engine import EngineResult
from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles


def remaining(limits, metrics, started):
    return dict(max_requests=limits['max_requests'] - metrics.http_requests,
                max_total_bytes=limits['max_total_bytes'] - metrics.downloaded_bytes,
                max_elapsed_seconds=limits['max_elapsed_seconds'] - (time.monotonic() - started),
                max_source_documents=limits['max_source_documents'] - metrics.parsed_documents)


def combine_metrics(*values):
    return ScanMetrics(**{f.name: sum(getattr(v, f.name) for v in values) for f in fields(ScanMetrics)})


def browser_report(out, target, hours, now):
    rows = []
    for row in out.get('articles', []):
        rows.append(Article(**{**row, 'date_status': DateStatus(row['date_status'])}))
    rows = classify_articles(merge_articles(rows), hours=hours, now=now)
    rows.sort(key=lambda a: a.published_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return DiscoveryReport(target, now, hours, mode=ScanMode.BROWSER,
        status=out['status'], incomplete=True, coverage_status='unverified', articles=rows,
        errors=list(out.get('warnings', [])), metrics=ScanMetrics(**out['metrics']))


async def automatic_scan(target, hours, limits, normal, *, no_learn=False,
                         prefer_browser=True, open_on_failure=False, renderer=None,
                         brain_factory=BrainStore, available=None):
    """normal(remaining_limits, now) returns EngineResult. One renderer at most.

    Learned browser-first routes are refreshed periodically via ordinary discovery;
    they never change access policies or make coverage claims. Explicit modes bypass
    this helper. Dependency absence is nonfatal. All phases share one budget.
    """
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    info = {'attempted': False, 'status': 'not_needed', 'strategy_saved': False}
    brain = None
    key = None
    hint = None
    ready = False
    try:
        parsed = urlsplit(target)
        ready = (parsed.path in ('', '/') and not parsed.query and not parsed.fragment
                 and 1 <= hours <= 720 and
                 (available if available is not None else find_spec('playwright') is not None))
        if ready and parsed.scheme == 'https':
            target_url(target)
            key = target_url(canonical_root(target))
        elif parsed.scheme != 'http':
            ready = False
    except (ValueError, TypeError, ImportError):
        ready = False
    if ready and prefer_browser:
        try:
            brain = brain_factory()
            hint = brain.get_browser_strategy(key) if key else None
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            info['memory_warning'] = type(exc).__name__
    first = bool(hint and hint['hours'] >= hours and hint['successes'] % 5 != 0)
    total = ScanMetrics()
    rendered = None
    final = None

    async def render():
        nonlocal rendered, total
        budget = remaining(limits, total, started)
        if min(budget.values()) <= 0 or budget['max_requests'] < 2:
            info['status'] = 'browser_budget_exhausted'
            return None
        info['attempted'] = True
        try:
            out = await (renderer or render_page)(key, hours, now=now, verify_candidates=8, **budget)
            rendered = browser_report(out, key, hours, now)
            total = combine_metrics(total, rendered.metrics)
            info.update(status=rendered.status, confirmed=len(rendered.confirmed),
                        unverified_candidates=len(out.get('unverified_links', [])), metrics=asdict(rendered.metrics))
            return rendered
        except (ValueError, OSError, RuntimeError) as exc:
            info.update(status='browser_unavailable', warning=type(exc).__name__)
            return None

    if first:
        info['route'] = 'learned_browser_first'
        r = await render()
        if r is not None and (r.confirmed or r.status in {'browser_policy_blocked', 'browser_access_restricted', 'browser_resource_limit'}):
            final = EngineResult(r, ExecutionPlan(mode=ScanMode.BROWSER), reasons=['learned_browser_route'])
        elif min(remaining(limits, total, started).values()) <= 0:
            final = EngineResult(r or DiscoveryReport(key, now, hours, mode=ScanMode.BROWSER,
                status='browser_resource_limit', incomplete=True), ExecutionPlan(mode=ScanMode.BROWSER))
    if final is None:
        budget = remaining(limits, total, started)
        final = await normal(budget, now)
        total = combine_metrics(total, final.report.metrics)
        info["direct_status"] = final.report.status
        if not final.report.confirmed and may_render(asdict(final.report)) and not info['attempted']:
            if ready:
                info['route'] = 'direct_then_browser'
                # Canonical redirect identity must match the validated target.
                try:
                    final_key = target_url(final.report.target_url)
                    key = final_key if canonical_redirect_allowed(target, final_key) else None
                except ValueError:
                    key = None
                if not key:
                    info['status'] = 'browser_target_unavailable'
                if key:
                    r = await render()
                    if r is not None and r.confirmed:
                        # Merge publication evidence without erasing contradictory dates.
                        rows = classify_articles(merge_articles(final.report.articles + r.articles), hours=hours, now=now)
                        rows.sort(key=lambda a: a.published_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
                        final.report.articles = rows
                        final.report.mode = ScanMode.BROWSER
                        final.plan = replace(final.plan, mode=ScanMode.BROWSER)
                        final.report.status = 'browser_results' if final.report.confirmed else 'browser_no_confirmed'
                        final.report.incomplete = True
                        final.report.coverage_status = 'unverified'
                    if r is not None:
                        final.report.errors.extend(r.errors)
                        if not final.report.confirmed and r.status in {'browser_policy_blocked','browser_access_restricted','browser_resource_limit'}:
                            final.report.status = r.status
                            final.report.incomplete = True
                            final.report.coverage_status = 'unverified'
            else:
                info['status'] = 'browser_dependency_or_target_unavailable'
        elif not final.report.confirmed and not info['attempted']:
            info['status'] = 'browser_not_eligible'
    # Store only a route that produced confirmed results surviving merge.
    if not no_learn and prefer_browser and brain is not None and key:
        try:
            if rendered is not None and rendered.confirmed and final.report.confirmed and final.report.mode == ScanMode.BROWSER:
                brain.save_browser_strategy(key, hours)
                info['strategy_saved'] = True
                final.brain_saved = True
            elif hint is not None and (first or final.report.confirmed or info["attempted"]):
                brain.clear_browser_strategy(target_url(canonical_root(target)))
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            info['memory_warning'] = type(exc).__name__
    if rendered is not None and final.report.mode != ScanMode.BROWSER:
        final.report.errors.append('Browser recovery: ' + rendered.status)
    total.duration_ms = (time.monotonic() - started) * 1000
    final.report.metrics = total
    final.reasons.append('automatic_browser:' + info['status'])
    if open_on_failure and not final.report.confirmed:
        try:
            url = target_url(target)
            info['manual_browser_requested'] = bool(webbrowser.open(url, new=2))
        except (ValueError, OSError, webbrowser.Error):
            info['manual_browser_requested'] = False
    return final, info
