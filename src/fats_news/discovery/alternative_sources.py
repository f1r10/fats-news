"""Explicit, bounded alternative lookups. Never fetch an indexed article.

Official-feed mode trusts only operator-approved structured endpoints. Index
metadata is independent of publisher publication evidence and never enters Brain.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlencode
import ipaddress
import json
import os
import re
import time
import unicodedata

import httpx

from fats_news.core.client import HTTPClient, ScanResourceLimit, cooldown_key
from fats_news.core.models import DiscoveryReport, ScanMetrics, ScanMode, SourceKind
from fats_news.discovery.homepage import discover_robots
from fats_news.discovery.canonical import canonical_root, www_related
from fats_news.parsers.registry import ParserRegistry
from fats_news.parsers.merge import merge_articles
from fats_news.parsers.dates import classify_articles

INDEX_ORIGIN = 'https://api.gdeltproject.org/'
INDEX_ENDPOINT = INDEX_ORIGIN + 'api/v2/doc/doc'
INDEX_MAX_RECORDS = 250
INDEX_MAX_HOURS = 720
INDEX_MAX_REQUESTS = 4
INDEX_MAX_BYTES = 2 * 1024 * 1024
INDEX_MAX_SECONDS = 20
FEED_LIMIT = 32
_HOST = re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')


def publisher_host(target):
    p = urlsplit(str(HTTPClient.validate_url(target)))
    if p.port not in (None, 443 if p.scheme == 'https' else 80):
        raise ValueError('Alternative sources require a standard HTTP(S) port')
    host = p.hostname.lower().rstrip('.')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError('Alternative sources require a publisher domain, not an IP')
    if not _HOST.fullmatch(host) or host.endswith(('.local', '.internal', '.localhost')):
        raise ValueError('Alternative sources require a public publisher domain')
    return host


def publisher_link(value, host):
    # Return only http(s) links on the exact named domain or its www alias.
    # This relationship is a display filter, NOT permission to request an origin.
    if not isinstance(value, str) or len(value) > 8192:
        return None
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or '\\' in value:
        return None
    try:
        p = urlsplit(value)
        if (p.scheme not in ('http', 'https') or not p.hostname or p.username is not None
            or p.password is not None or p.port not in (None, 443 if p.scheme == 'https' else 80)
            or not www_related(host, p.hostname.lower().rstrip('.'))
            or p.path in ('', '/')):
            return None
        return p._replace(fragment='').geturl()
    except ValueError:
        return None


@dataclass(slots=True)
class IndexLookup:
    target_url: str
    checked_at: datetime
    observed_window_hours: int
    provider: str = 'GDELT DOC 2.0'
    status: str = 'index_unavailable'
    incomplete: bool = True
    coverage_status: str = 'unverified'
    capped: bool = False
    raw_count: int = 0
    filtered_count: int = 0
    matched_count: int = 0
    articles: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: ScanMetrics = field(default_factory=ScanMetrics)


def index_query(host, hours, now):
    base = host[4:] if host.startswith('www.') else host
    # Domain is a discovery filter; returned URLs are independently validated.
    # The broader domain operator tolerates index normalization of www aliases.
    return INDEX_ENDPOINT + '?' + urlencode({
        'query': 'domain:' + base, 'mode': 'artlist', 'format': 'json',
        'sort': 'datedesc', 'maxrecords': INDEX_MAX_RECORDS,
        'startdatetime': (now - timedelta(hours=hours)).strftime('%Y%m%d%H%M%S'),
        'enddatetime': now.strftime('%Y%m%d%H%M%S'),
    })


def parse_index_payload(payload, host, now, hours, exclude=()):
    if not isinstance(payload, dict) or not isinstance(payload.get('articles'), list):
        raise ValueError('Expected a GDELT ArtList JSON object with an articles array')
    rows = payload['articles']
    cutoff = now - timedelta(hours=hours)
    excluded = {publisher_link(u, host) for u in exclude}
    found = {}
    for row in rows[:INDEX_MAX_RECORDS]:
        if not isinstance(row, dict):
            continue
        url = publisher_link(row.get('url'), host)
        stamp = row.get('seendate')
        if not url or url in excluded or not isinstance(stamp, str) or not re.fullmatch(r'\d{8}T\d{6}Z', stamp):
            continue
        try:
            seen = datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not cutoff <= seen <= now:
            continue
        title = row.get('title')
        title = ' '.join(''.join(c for c in title if unicodedata.category(c) not in ('Cc', 'Cf')).split())[:1000] if isinstance(title, str) else None
        item = {'url': url, 'title': title or None, 'seen_at': seen.isoformat(),
                'published_at': None, 'date_status': 'INDEX_DISCOVERED',
                'discovery_method': 'gdelt_doc', 'source': 'GDELT DOC 2.0'}
        if url not in found or item['seen_at'] > found[url]['seen_at']:
            found[url] = item
    result = sorted(found.values(), key=lambda a: (a['seen_at'], a['url']), reverse=True)
    return result, len(rows), len(rows) - len(result)


async def lookup_index(target, hours, *, now=None, exclude=(), transport=None,
                       max_requests=INDEX_MAX_REQUESTS, max_total_bytes=INDEX_MAX_BYTES,
                       max_elapsed_seconds=INDEX_MAX_SECONDS):
    started = time.perf_counter()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out = IndexLookup(target, now, hours)
    try:
        host = publisher_host(target)
        if not 1 <= hours <= INDEX_MAX_HOURS:
            raise ValueError('Index lookup supports 1–720 hours')
        url = index_query(host, hours, now)
        async with HTTPClient(metrics=out.metrics, transport=transport, retries=0,
                              max_requests=min(max_requests, INDEX_MAX_REQUESTS), max_response_bytes=min(max_total_bytes, INDEX_MAX_BYTES),
                              max_total_bytes=min(max_total_bytes, INDEX_MAX_BYTES), max_elapsed_seconds=min(max_elapsed_seconds, INDEX_MAX_SECONDS),
                              max_source_documents=1) as client:
            policy = await discover_robots(client, INDEX_ORIGIN, exact_origin=True)
            if not policy.permits(url):
                out.status = 'index_policy_blocked'
                out.warnings.extend(policy.errors or ['Index API endpoint is not permitted by robots.txt'])
                return out
            # Only the documented API endpoint and exact request may be fetched.
            # Never follow publisher URLs or external redirects.
            expected = httpx.URL(url)
            response = await client.get(url, secure_source_redirect=True,
                url_guard=lambda dest: httpx.URL(dest) == expected and policy.permits(dest))
            if not response.ok:
                out.status = 'index_rate_limited' if response.status_code == 429 or client.rate_limited(url) else 'index_http_error'
                out.warnings.append(f'GDELT HTTP {response.status_code}')
                return out
            payload = json.loads(response.content)
            out.articles, out.raw_count, out.filtered_count = parse_index_payload(payload, host, now, hours, exclude)
            out.matched_count = len(out.articles)
            out.metrics.parsed_documents = 1
            out.metrics.executed_sources = 1
            out.capped = out.raw_count >= INDEX_MAX_RECORDS
            if out.capped:
                out.warnings.append('Provider returned at least 250 records; additional matches may exist')
            out.status = 'index_results' if out.articles else 'index_empty'
    except ScanResourceLimit as exc:
        out.status = 'index_resource_limit'
        out.warnings.append(str(exc))
    except Exception as exc:
        out.status = 'index_unavailable'
        out.warnings.append(f'{type(exc).__name__}: {exc}')
    finally:
        out.metrics.duration_ms = (time.perf_counter() - started) * 1000
    return out


def approved_feeds(target, supplied=(), *, optional=False):
    """Explicit CLI endpoints or a local, operator-maintained mapping."""
    if supplied:
        values = list(supplied)
    else:
        path = Path(os.getenv('FAST_NEWS_PUBLISHER_FEEDS_FILE', 'data/publisher-feeds.json'))
        if not path.exists():
            if optional:
                return []
            raise ValueError('No approved feeds configured; supply --feed or create data/publisher-feeds.json')
        if not path.is_file():
            raise ValueError('Approved feed configuration is not a regular file')
        if path.stat().st_size > 256 * 1024:
            raise ValueError('Approved feed configuration exceeds 256 KiB')
        mapping = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(mapping, dict):
            raise ValueError('Approved feed configuration must be a JSON object')
        key = canonical_root(target)
        if optional and key not in mapping:
            return []
        values = mapping.get(key, [])
    if not isinstance(values, list) or not 1 <= len(values) <= FEED_LIMIT:
        raise ValueError('Configure 1–32 approved feed endpoints for the exact publisher origin')
    result = []
    for value in values:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError('Invalid approved feed endpoint')
        p = urlsplit(value)
        if (p.scheme != 'https' or not p.hostname or p.port not in (None, 443)
            or p.username is not None or p.password is not None or p.fragment
            or (p.path in ('', '/') and not p.query)):
            raise ValueError('Approved feeds must be exact public HTTPS endpoints')
        publisher_host(value)
        normalized = str(HTTPClient.validate_url(value))
        if normalized not in result:
            result.append(normalized)
    return result


async def scan_approved_feeds(target, hours, endpoints, *, now=None, transport=None, json_lists=(), discover_directory=False, **limits):
    from fats_news.discovery.structured_lists import parse_json_list
    started = time.perf_counter()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    host = publisher_host(target)
    if discover_directory and (endpoints or json_lists):
        raise ValueError("Directory mode cannot be combined with configured endpoints")
    endpoints = [] if discover_directory else approved_feeds(target, endpoints) if endpoints or not json_lists else []
    json_by_url = {src.url: src for src in json_lists}
    endpoints = list(dict.fromkeys([*endpoints, *json_by_url]))
    if not discover_directory and not 1 <= len(endpoints) <= FEED_LIMIT:
        raise ValueError('Configure 1–32 total approved structured endpoints')
    report = DiscoveryReport(canonical_root(target), now, hours, mode=ScanMode.FEEDS,
                             status='feed_results', incomplete=True)
    report.authorized_source_roots = list(endpoints)
    report.discovered_sources = list(endpoints)
    report.errors.append('Approved structured snapshots only; publisher coverage is unverified and pagination is not followed' if json_by_url else 'Approved feed snapshots only; publisher coverage is unverified and pagination is not followed')
    policies = {}
    stopped_origins = set()
    parsed = []
    # Keep the directory lookup and feed requests in one client/budget.
    # The existing SITE-LEARN client honors advertised robots pacing.
    if discover_directory:
        from fats_news.brain.site_learning import SiteLearningClient
        from fats_news.discovery.homepage import discover_homepage
        client_type=SiteLearningClient
    else:
        client_type=HTTPClient
    async with client_type(metrics=report.metrics, transport=transport, retries=0, **limits) as client:
        if discover_directory:
            home=await discover_homepage(client,target,feed_directory_limit=FEED_LIMIT)
            policy=home.policy
            report.target_url=policy.root_url
            report.errors=["Publisher-advertised feed snapshots only; no article crawling or sitemap expansion. Coverage is unverified."]
            report.errors.extend(home.errors)
            if (not policy.allowed or client.access_denial_seen or client.access_blocked(policy.root_url)
                    or client.rate_limited(policy.root_url) or client.server_failure_seen):
                report.status="feed_access_restricted"
            elif not client.resource_limited:
                endpoints=list(dict.fromkeys(u for u in home.feed_urls if policy.permits(u)))[:FEED_LIMIT]
                policies[canonical_root(policy.root_url)]=policy
            report.discovered_sources=list(endpoints)
            if not endpoints and report.status!="feed_access_restricted" and not client.resource_limited:
                report.errors.append("No permitted advertised or reviewed RSS endpoints found; this is not evidence of zero published articles.")
            # Advertised same-origin URLs are not externally approved roots.
            report.authorized_source_roots=[]
        for url in endpoints:
            if discover_directory and (client.access_denial_seen or client.access_blocked(url)
                    or client.rate_limited(url) or client.server_failure_seen):
                report.status="feed_access_restricted"
                break
            if client.resource_limited:
                report.status = 'resource_limit'
                break
            origin = canonical_root(url)
            stop_key = cooldown_key(url)
            if stop_key in stopped_origins:
                continue
            if not client.reserve_sources(1):
                report.status = 'resource_limit'
                break
            try:
                if origin not in policies:
                    policies[origin] = await discover_robots(client, origin, exact_origin=True)
                policy = policies[origin]
                if not policy.permits(url):
                    report.errors.extend(f'{origin}: {e}' for e in policy.errors)
                    report.errors.append(f'{url}: feed robots policy unavailable or restricted')
                    if not policy.allowed:
                        stopped_origins.add(stop_key)
                    continue
                response = await client.get(url, secure_source_redirect=True, url_guard=policy.source_guard(url))
                if not response.ok:
                    report.errors.append(f'{url}: HTTP {response.status_code}')
                    if response.status_code in (401, 403, 429) or client.rate_limited(url):
                        stopped_origins.add(stop_key)
                    continue
                if url in json_by_url:
                    articles, capped = parse_json_list(response.content, json_by_url[url], response.url, host)
                    if capped:
                        report.errors.append(f'{url}: configured JSON list capped at 2000 rows')
                    links = []
                else:
                    doc = ParserRegistry().parse(response.content, response.url,
                        extra_limit=client.decoded_document_budget(), account=client.account_decoded_document)
                    if doc.kind not in (SourceKind.RSS, SourceKind.ATOM, SourceKind.JSON_API, SourceKind.NEWS_SITEMAP):
                        raise ValueError('Not a supported structured publication feed')
                    articles, links = doc.articles, doc.links
                report.metrics.parsed_documents += 1
                report.executed_sources.append(url)
                report.metrics.executed_sources += 1
                for article in articles:
                    link = publisher_link(article.url, host)
                    if link:
                        article.url = link
                        article.metadata['source_document'] = response.url
                        parsed.append(article)
                if links:
                    report.errors.append(f'{url}: additional feed pages not requested in feed-only mode')
            except ScanResourceLimit as exc:
                report.status = 'resource_limit'
                report.errors.append(str(exc))
                break
            except Exception as exc:
                report.errors.append(f'{url}: {type(exc).__name__}: {exc}')
                if client.access_blocked(url) or client.rate_limited(url) or client.server_blocked(url):
                    stopped_origins.add(stop_key)
        if client.resource_limited:
            report.status = 'resource_limit'
        elif discover_directory and (client.access_denial_seen or client.server_failure_seen
                or any(client.access_blocked(u) or client.rate_limited(u) for u in endpoints)):
            report.status="feed_access_restricted"
            report.errors.append("Publisher restricted access; stopped further requests and retained only results already received.")
    report.articles = classify_articles(merge_articles(parsed), hours=hours, now=now)
    report.articles.sort(key=lambda a: (a.published_at or datetime.min.replace(tzinfo=timezone.utc), a.url), reverse=True)
    if report.status not in ('resource_limit','feed_access_restricted'):
        report.status = 'feed_results' if report.confirmed else 'feed_no_confirmed' if report.executed_sources else 'feed_unavailable'
    if discover_directory and report.executed_sources and not report.confirmed:
        if report.articles and all(a.date_status.value=="OUT_OF_RANGE" for a in report.articles):
            report.errors.append("All returned feed articles predate the requested window; the feed snapshot may be stale.")
    report.metrics.discovered_sources = len(endpoints)
    report.metrics.duration_ms = (time.perf_counter() - started) * 1000
    return report
