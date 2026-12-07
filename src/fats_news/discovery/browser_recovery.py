"""Bounded, policy-checked browser renderer; Playwright is imported lazily."""
import asyncio
import shutil
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fats_news.core.client import HTTPClient, AccessChallenge, AccessDeniedBurst, HostCooldown, ScanResourceLimit
from fats_news.core.models import ScanMetrics, DateStatus
from fats_news.discovery.alternative_sources import publisher_host, publisher_link
from fats_news.discovery.homepage import discover_robots
from fats_news.discovery.article_candidates import extract_html_links
from fats_news.parsers.html_publication import parse_listing_html
from fats_news.parsers.registry import ParserRegistry, UnsupportedDocument
from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles
from fats_news.parsers.article import parse_article_html

# Do not turn authentication, robot restrictions, cooldowns or hard limits into
# additional automatic access attempts. Unknown statuses also fail closed.
ELIGIBLE = {'complete', 'extraction_failure', 'provisional_results', 'feed_no_confirmed', 'source_limit'}
BLOCKED_CODES = {401, 403, 407, 429, 451, 503}
MAX_BODY = 4 * 1024 * 1024
MAX_REQUESTS = 24
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 30


def target_url(raw):
    p = urlsplit(raw)
    if p.scheme != 'https' or p.port not in (None, 443) or p.username is not None or p.password is not None or p.fragment:
        raise ValueError('Enter an HTTPS public publisher URL without credentials or fragment')
    publisher_host(raw)
    return str(HTTPClient.validate_url(raw))


def may_render(report):
    counts = report.get('counts') or {}
    # CLI JSON report stores articles, not the computed counts property.
    if counts.get('CONFIRMED', 0) or any(a.get('date_status') == 'CONFIRMED' for a in report.get('articles', [])):
        return False
    if report.get('status') not in ELIGIBLE:
        return False
    # Mixed/provisional results may also contain denial evidence.
    errors = ' '.join(map(str, report.get('errors', []))).lower()
    return not any(x in errors for x in ('access challenge', 'accesschallenge', 'access denied', 'accessdenied', 'http 401', 'http 403', 'http 407', 'http 429', 'http 451', 'http 503', 'robots.txt:', 'blocked by robots', 'rate limit', 'cooldown'))


def blocked_response(response):
    if response.status_code in BLOCKED_CODES:
        return True
    if response.headers.get('cf-mitigated', '').lower() == 'challenge':
        return True
    head = response.content[:65536].lower()
    return any(s in head for s in (b'/cdn-cgi/challenge-platform/', b'cf-chl-', b'<title>just a moment', b'<title>access denied', b'<title>captcha'))


def permitted_resource(policy, url, method, kind):
    try:
        return (method == 'GET' and kind in {'script', 'xhr', 'fetch'} and
                target_url(url) == url and policy.in_scope(url) and policy.permits(url))
    except (TypeError, ValueError):
        return False


def response_headers(response):
    # Client has already decoded response compression. Never transfer login or
    # tracking cookies, redirects or download instructions into the browser.
    allowed = {'content-type', 'content-security-policy', 'content-security-policy-report-only',
               'x-content-type-options', 'cross-origin-resource-policy', 'cross-origin-opener-policy',
               'cross-origin-embedder-policy', 'referrer-policy'}
    return {k.lower(): v for k, v in response.headers.items() if k.lower() in allowed}


def result(target, hours, now, status, metrics, articles=(), candidates=(), warnings=()):
    host = publisher_host(target)
    scoped = [a for a in articles if publisher_link(a.url, host)]
    rows = classify_articles(merge_articles(scoped), hours=hours, now=now)
    rows.sort(key=lambda a: a.published_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    counts = {s.value: sum(a.date_status == s for a in rows) for s in DateStatus}
    confirmed_urls = {a.url for a in rows if a.date_status == DateStatus.CONFIRMED}
    return {'target': target, 'mode': 'BROWSER', 'status': status, 'incomplete': True,
            'coverage': 'unverified', 'checked_at': now.isoformat(), 'hours': hours,
            'counts': counts, 'articles': [asdict(a) for a in rows],
            'unverified_links': list(dict.fromkeys(u for u in candidates if publisher_link(u, host) and u not in confirmed_urls))[:200],
            'warnings': list(warnings), 'metrics': asdict(metrics), 'brain_saved': False}


async def render_page(target, hours, *, headed=False, transport=None, renderer=None,
                      now=None, max_requests=MAX_REQUESTS, max_total_bytes=MAX_TOTAL_BYTES,
                      max_elapsed_seconds=MAX_SECONDS, max_source_documents=MAX_REQUESTS,
                      verify_candidates=0, client_factory=HTTPClient):
    target = target_url(target)
    if not 1 <= hours <= 720:
        raise ValueError('Hours must be 1–720')
    now = now or datetime.now(timezone.utc)
    max_requests = min(MAX_REQUESTS, max_requests)
    max_total_bytes = min(MAX_TOTAL_BYTES, max_total_bytes)
    max_elapsed_seconds = min(MAX_SECONDS, max_elapsed_seconds)
    max_source_documents = min(MAX_REQUESTS, max_source_documents)
    if min(max_requests, max_total_bytes, max_elapsed_seconds, max_source_documents) <= 0:
        raise ValueError("Invalid browser budget")
    metrics = ScanMetrics()
    start = time.monotonic()
    warnings = []
    articles, candidates, structured_sources = [], [], []
    status = 'browser_unavailable'
    try:
        async with asyncio.timeout(max_elapsed_seconds):
            async with client_factory(metrics=metrics, retries=0, transport=transport,
                                  max_requests=max_requests, max_response_bytes=min(MAX_BODY, max_total_bytes),
                                  max_total_bytes=max_total_bytes, max_elapsed_seconds=max_elapsed_seconds,
                                  per_host_concurrency=2) as client:
                policy = await discover_robots(client, target, exact_origin=True)
                if not policy.permits(target):
                    status = 'browser_policy_blocked'
                    warnings.extend(policy.errors or ['Target path restricted by robots.txt'])
                else:
                    initial = await client.get(target, url_guard=policy.source_guard(target), secure_source_redirect=True)
                    if blocked_response(initial):
                        status = 'browser_access_restricted'
                    elif initial.status_code != 200 or initial.url != target or 'html' not in initial.headers.get('content-type', '').lower():
                        status = 'browser_not_renderable'
                    else:
                        # Renderer imports Playwright lazily: no dependency for normal scans/tests.
                        body, captured, notes, stopped = await (renderer or chromium_render)(client, policy, initial, headed=headed)
                        warnings.extend(notes)
                        if stopped:
                            status = 'browser_resource_limit' if stopped == 'resource_limit' else 'browser_access_restricted'
                        else:
                            for source, doc in captured:
                                if metrics.parsed_documents >= max_source_documents:
                                    break
                                if not policy.permits(source):
                                    continue
                                metrics.parsed_documents += 1
                                try:
                                    parsed = ParserRegistry().parse(doc, source, allow_custom_json=True)
                                except (UnsupportedDocument, ValueError, RecursionError):
                                    continue
                                articles.extend(replace(a, discovery_method='browser_structured_response') for a in parsed.articles)
                                if parsed.articles and any(a.date_status == DateStatus.CONFIRMED
                                        for a in classify_articles(merge_articles(parsed.articles), hours=hours, now=now)):
                                    structured_sources.append(source)
                            if body and metrics.parsed_documents < max_source_documents:
                                metrics.parsed_documents += 1
                                articles.extend(replace(a, discovery_method='browser_rendered_listing') for a in parse_listing_html(body, target))
                                candidates.extend(extract_html_links(body, target))
                            # Only verify bounded ranked candidates if listing data has no recent publication evidence.
                            recent = classify_articles(merge_articles(articles), hours=hours, now=now)
                            if verify_candidates and not any(a.date_status == DateStatus.CONFIRMED for a in recent):
                                attempted = 0
                                known = {a.url for a in recent if a.published_at is not None}
                                for url in dict.fromkeys([a.url for a in recent if a.published_at is None] + candidates):
                                    if (attempted >= min(8, verify_candidates) or metrics.parsed_documents >= max_source_documents
                                        or metrics.http_requests >= max_requests):
                                        break
                                    if url in known or not policy.permits(url):
                                        continue
                                    attempted += 1
                                    page = await client.get(url, url_guard=policy.source_guard(url), secure_source_redirect=True)
                                    if blocked_response(page):
                                        raise AccessChallenge('Browser candidate access restricted')
                                    if page.status_code != 200 or not policy.permits(page.url) or 'html' not in page.headers.get('content-type', '').lower():
                                        continue
                                    metrics.parsed_documents += 1
                                    article = parse_article_html(page.content, page.url)
                                    if article is not None and article.published_at is not None:
                                        articles.append(replace(article, discovery_method='browser_article_verification'))
                            status = 'browser_results' if articles else 'browser_no_confirmed'
    except (AccessChallenge, AccessDeniedBurst, HostCooldown) as exc:
        status = 'browser_access_restricted'
        warnings.append(str(exc))
    except (ScanResourceLimit, TimeoutError) as exc:
        status = 'browser_resource_limit'
        warnings.append(str(exc) or 'Time budget reached')
    except Exception as exc:
        warnings.append(f'{type(exc).__name__}: {str(exc)[:300]}')
    if status != 'browser_results' and status != 'browser_no_confirmed':
        articles, candidates = [], []
    metrics.duration_ms = (time.monotonic() - start) * 1000
    out = result(target, hours, now, status, metrics, articles, candidates, warnings)
    out['structured_sources'] = list(dict.fromkeys(structured_sources))[:4] if status == 'browser_results' else []
    if out['status'] == 'browser_results' and not out['counts']['CONFIRMED']:
        out['status'] = 'browser_no_confirmed'
    return out


async def chromium_render(client, policy, initial, *, headed):
    from playwright.async_api import async_playwright
    captured, notes = [], []
    stopped = False
    initial_used = False
    # Use the installed/bundled Chromium without stealth, personal profiles,
    # credentials or cookie reuse. A dead local proxy is defense in depth:
    # routed requests are fulfilled from the policy-checked HTTP client.
    async with async_playwright() as pw:
        executable = shutil.which('chromium') or shutil.which('chromium-browser')
        browser = await pw.chromium.launch(headless=not headed, chromium_sandbox=True,
            executable_path=executable, timeout=10000, proxy={'server': 'http://127.0.0.1:9'},
            args=['--proxy-bypass-list=<-loopback>'])
        try:
            context = await browser.new_context(service_workers='block', accept_downloads=False,
                                                ignore_https_errors=False)
            async def block_socket(ws):
                await ws.close()
            await context.route_web_socket('**/*', block_socket)
            async def handle(route):
                nonlocal stopped, initial_used
                req = route.request
                if stopped:
                    return await route.abort()
                if req.url == initial.url and req.method == 'GET' and req.resource_type == 'document' and not initial_used:
                    initial_used = True
                    return await route.fulfill(status=200, headers=response_headers(initial), body=initial.content)
                if not permitted_resource(policy, req.url, req.method, req.resource_type):
                    return await route.abort()
                try:
                    response = await client.get(req.url, url_guard=policy.source_guard(req.url), secure_source_redirect=True)
                    if blocked_response(response):
                        stopped = True
                        notes.append(f'Access restriction: HTTP {response.status_code}')
                        return await route.abort()
                    if response.status_code != 200 or response.url != req.url:
                        return await route.abort()
                    if req.resource_type in {'xhr','fetch'} and response.content.lstrip().startswith((b'{',b'[',b'<?xml',b'<rss',b'<feed')):
                        captured.append((req.url, response.content))
                    await route.fulfill(status=200, headers=response_headers(response), body=response.content)
                except (AccessChallenge, AccessDeniedBurst, HostCooldown, ScanResourceLimit) as exc:
                    stopped = 'resource_limit' if isinstance(exc, ScanResourceLimit) else True
                    notes.append(f'{type(exc).__name__}: {str(exc)[:200]}')
                    await route.abort()
                except Exception as exc:
                    notes.append(f'{type(exc).__name__}: {str(exc)[:160]}')
                    await route.abort()
            await context.route('**/*', handle)
            page = await context.new_page()
            await page.goto(initial.url, wait_until='domcontentloaded', timeout=12000)
            # Fixed bounded settling time; no challenge interaction, reload,
            # automatic clicks, scrolling, login or consent manipulation.
            if not stopped:
                await page.wait_for_timeout(1500)
            html = (await page.content()).encode('utf-8') if not stopped else b''
            if len(html) > MAX_BODY:
                raise ScanResourceLimit('Rendered DOM exceeds body limit')
            if any(x in html[:65536].lower() for x in (b'cf-chl-', b'<title>just a moment', b'/cdn-cgi/challenge-platform/')):
                stopped = True
            return html, captured, notes, stopped
        finally:
            await browser.close()
