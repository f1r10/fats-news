"""Regression fixtures derived from publisher display formats, not live calls."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from zipfile import ZipFile

import pytest

from fats_news.parsers.dates import parse_publication_date
from fats_news.parsers.article import parse_article_html
from tools.build_publisher_catalog import CatalogBuilder


@pytest.mark.parametrize('raw, expected', [
    ('06-12-2026 06:45', datetime(2026, 12, 6, 3, 45, tzinfo=timezone.utc)),
    ('12:41:00 06 -01- 2026', datetime(2026, 1, 6, 9, 41, tzinfo=timezone.utc)),
    ('السبت - pm 03:01 | 2026-12-05', datetime(2026, 12, 5, 12, 1, tzinfo=timezone.utc)),
    ('02:07 م 04/08/2026', datetime(2026, 8, 4, 11, 7, tzinfo=timezone.utc)),
    ('١٢:٠٠ ص ٠٦/١٢/٢٠٢٦', datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)),
])
def test_full_local_publisher_formats(raw, expected):
    assert parse_publication_date(raw) is None
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Amman')) == expected


@pytest.mark.parametrize('raw', ['منذ 4 ساعات', '06-12-2026', 'pm 13:01 | 2026-12-05',
                                '02:07 م 31/02/2026', '02:07 م 04/08'])
def test_ambiguous_or_invalid_dates_stay_unknown(raw):
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Amman')) is None


@pytest.mark.parametrize('host, label, expected', [
    ('alanbatnews.net', 'تاريخ النشر : السبت - pm 03:01 | 2026-12-05',
     datetime(2026, 12, 5, 12, 1, tzinfo=timezone.utc)),
    ('almamlakatv.com', 'تاريخ الإنشاء: 06-12-2026 06:45',
     datetime(2026, 12, 6, 3, 45, tzinfo=timezone.utc)),
    ('other.example', 'تاريخ الإنشاء: 06-12-2026 06:45', None),
])
def test_article_header_publication_labels(monkeypatch, host, label, expected):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES', json.dumps({host: 'Asia/Amman'}))
    body = ('<html><head><meta property="og:type" content="article"></head>'
            '<body><header><h1>A publisher article</h1><span>' + label + '</span>'
            '<span class="updated"><time datetime="2026-12-06T15:00:00Z">Update</time></span>'
            '</header></body></html>').encode()
    assert parse_article_html(body, 'https://' + host + '/article/1').published_at == expected


def test_reviewed_listing_precedes_currency(tmp_path):
    p = tmp_path / 'archive.zip'
    root = 'https://www.masrawy.com/'
    with ZipFile(p, 'w') as archive:
        archive.writestr('profiles/site.json', json.dumps({'base_url': root,
            'strategies': {'new': [{'type': 'listing_poll', 'urls': [root, root+'currency',
                root+'currency?currency=usd', root+'currency?currency=eur', root+'today']} ]}}))
    builder = CatalogBuilder()
    builder.news_gatherer(p)
    entry = builder.build(1)['sites'][root]
    assert entry['listing_sources'][:2] == [root+'Today', root+'channel/news']
    assert 'reviewed-public-listing' in entry['provenance']


def test_html_decoder_respects_declared_legacy_encoding():
    from fats_news.parsers.html_dom import html_document
    markup = '<html><head><meta charset="windows-1251"></head><body><h1>Новости</h1></body></html>'
    assert html_document(markup.encode('cp1251')).xpath('//h1')[0].text == 'Новости'


def test_article_path_dates_only_prioritize_candidates():
    from fats_news.brain.models import SiteProfile
    from fats_news.discovery.article_candidates import rank_candidates
    root = 'https://publisher.example/'
    old = root + 'news/2022/07/11/1006/old-story'
    fresh = root + 'news/2026/12/06/1234/new-story'
    reverse = root + 'article/06/12/2026/new-story'
    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    assert rank_candidates([old, fresh, reverse], SiteProfile(site_url=root),
                           checked_at=now, limit=2) == [fresh, reverse]
    # The URL cannot establish an article date.
    assert parse_article_html(b'<html><head><meta property="og:type" content="article"></head><h1>News</h1></html>', fresh).published_at is None


@pytest.mark.asyncio
async def test_explicit_category_with_og_article_metadata_is_listing(tmp_path, monkeypatch):
    import httpx
    from fats_news.engine import NewsEngine
    from fats_news.brain.store import BrainStore
    from tools.build_publisher_catalog import atomic_json
    root = 'https://publisher.example.com/'
    listing = root + 'category'
    catalog = tmp_path / 'catalog.json'
    atomic_json(catalog, {'schema_version': 1, 'sites': {
        root: {'sources': [], 'listing_sources': [listing]},
    }})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG', str(catalog))
    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)

    def handler(req):
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        if req.url.path == '/':
            return httpx.Response(200, text='<html><body>News</body></html>')
        if str(req.url) == listing:
            links = ''.join(f'<h2><a href="/news/story-{i}">Confirmed news story {i}</a></h2>' for i in range(3))
            return httpx.Response(200, text='<html><head><meta property="og:type" content="article"></head><main>'+links+'</main></html>', headers={'content-type': 'text/html'})
        if req.url.path.startswith('/news/'):
            return httpx.Response(200, text='<html><head><meta property="og:type" content="article">'
                '<meta property="article:published_time" content="2026-12-06T15:00:00Z">'
                '</head><h1>Actual article</h1></html>')
        return httpx.Response(404)

    engine = NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(handler))
    result = await engine.scan(root, hours=24, now=now)
    assert {a.url for a in result.report.confirmed} == {root+f'news/story-{i}' for i in range(3)}
    assert result.report.coverage_status == 'unverified'


def test_unknown_date_reasons_do_not_store_raw_values(tmp_path):
    from tools.validate_publishers import write_diagnostics
    report = {'articles': [
        {'date_status': 'UNKNOWN_DATE', 'metadata': {'publication_raw': ['06-12-2026 06:45']}},
        {'date_status': 'UNKNOWN_DATE', 'metadata': {'publication_conflict': True}},
        {'date_status': 'UNKNOWN_DATE', 'metadata': {}},
        {'date_status': 'UNKNOWN_DATE', 'metadata': {'publication_raw': ['opaque-value']}},
    ]}
    write_diagnostics(tmp_path, 'https://publisher.example.com/', 24, {'report': report})
    raw = (tmp_path/'publisher.example.com.24h.json').read_text()
    reasons = json.loads(raw)['unknown_date_reasons']
    assert reasons == {'local_clock_without_resolved_timezone': 1,
                       'conflicting_publication_evidence': 1,
                       'no_parseable_publication_evidence': 1,
                       'unresolved_publication_field': 1}
    assert 'opaque-value' not in raw and '06-12-2026 06:45' not in raw


@pytest.mark.asyncio
async def test_multiple_undated_catalog_lists_leave_room_for_other_roots():
    import httpx
    from fats_news.core.client import HTTPClient
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.discovery.sources import discover_sources
    root = 'https://publisher.example.com/'
    first, second = root+'latest', root+'world'
    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path in ('/latest', '/world'):
            page = int(req.url.params.get('page', '1'))
            slug = req.url.path.strip('/')
            return httpx.Response(200, text=(
                f'<html><body><main><h2><a href="/news/{slug}-{page}">Actual headline {slug} {page}</a></h2>'
                f'<a rel="next" href="?page={page+1}">Next</a></main></body></html>'),
                headers={'content-type': 'text/html'})
        if req.url.path.startswith('/news/'):
            return httpx.Response(200, text='<html><head><meta property="og:type" content="article">'
                '<meta property="article:published_time" content="2026-12-06T15:00:00Z">'
                '</head><h1>Actual article</h1></html>')
        raise AssertionError(str(req.url))

    async with HTTPClient(transport=httpx.MockTransport(handler), max_source_documents=9) as client:
        result = await discover_sources(client, [first, second], AccessPolicy(root, allowed=True),
            now=now, prefer_wordpress=True, html_listing_urls={first, second},
            early_listing_urls={first, second})
        assert not client.resource_limited
    assert {a.url for a in result.articles if a.published_at} == {
        root+f'news/{slug}-{i}' for slug in ('latest','world') for i in range(1,4)}
    assert result.pagination_incomplete and result.truncated
    assert not any('page=4' in url for url in calls)
    assert any('undated listing pagination deferred' in msg for msg in result.errors)


def test_baseline_empty_groups_do_not_recontact_restricted_sites(tmp_path):
    from tools.validate_publishers import connect, record, failure_row, baseline_empty_queue
    roots = ['https://first.example/', 'https://second.example/', 'https://third.example/']
    journal = tmp_path/'old.sqlite3'
    db = connect(journal)
    for root, status in zip(roots, ('extraction_failure', 'access_challenge', 'resource_limit')):
        record(db, failure_row(root, 24, status, 1))
    db.close()
    assert baseline_empty_queue(roots, journal, 24, group='direct') == [roots[0], roots[2]]
    assert baseline_empty_queue(roots, journal, 24, group='index') == [roots[1]]


@pytest.mark.asyncio
async def test_index_batch_stops_on_rate_limit_and_never_promotes_seen_dates(tmp_path):
    import sqlite3
    from types import SimpleNamespace
    from tools.validate_index_recovery import SCHEMA, run, summarize
    roots = ['https://first.example/', 'https://second.example/', 'https://third.example/']
    calls, pauses = [], []

    async def lookup(url, hours, *, now):
        calls.append(url)
        return SimpleNamespace(checked_at=now, status='index_results' if len(calls)==1 else 'index_rate_limited',
            matched_count=5 if len(calls)==1 else 0, capped=False,
            metrics=SimpleNamespace(http_requests=2, duration_ms=25))

    async def sleep(value):
        pauses.append(value)

    with sqlite3.connect(tmp_path/'index.sqlite3') as db:
        db.execute(SCHEMA)
        await run(roots, db, 24, lookup=lookup, sleep=sleep)
        out = summarize(roots, db, 24)
    assert calls == roots[:2] and pauses == [15]
    assert out['remaining'] == 1 and out['index_discovered_sum'] == 5
    assert out['confirmed_publication_count'] == 0 and out['publisher_requests'] == 0


@pytest.mark.asyncio
async def test_exact_xinhua_mapping_preserves_unknown_and_verifies_article():
    import httpx
    from fats_news.parsers.custom_json import XINHUA_LIST
    from fats_news.parsers.registry import ParserRegistry, UnsupportedDocument
    from fats_news.core.client import HTTPClient
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.discovery.sources import discover_sources
    root = 'https://english.news.cn/'
    article = root+'20261206/story.html'
    payload = {'datasource': [
        {'publishUrl': article, 'publishTime': '2026-12-06 15:00:00', 'title': 'A real article'},
        {'publishUrl': 'https://news.cn/story.html', 'publishTime': '2026-12-06 15:00:00', 'title': 'Other edition'},
    ]}
    doc = ParserRegistry().parse(json.dumps(payload).encode(), XINHUA_LIST, allow_custom_json=True)
    assert len(doc.articles) == 1 and doc.articles[0].published_at is None
    with pytest.raises(UnsupportedDocument):
        ParserRegistry().parse(json.dumps(payload).encode(), root+'other.json', allow_custom_json=True)

    def handler(req):
        if str(req.url) == XINHUA_LIST:
            return httpx.Response(200, json=payload)
        assert str(req.url) == article
        return httpx.Response(200, text='<html><head><meta property="og:type" content="article">'
            '<meta property="article:published_time" content="2026-12-06T15:00:00Z">'
            '</head><h1>A real article</h1></html>')

    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [XINHUA_LIST], AccessPolicy(root, allowed=True), now=now)
    assert len(result.articles) == 1
    assert result.articles[0].published_at == datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
    assert any('snapshot coverage is provisional' in msg for msg in result.errors)


@pytest.mark.asyncio
async def test_dated_catalog_cohort_defers_unneeded_inventory(tmp_path, monkeypatch):
    import httpx
    from fats_news.engine import NewsEngine
    from fats_news.brain.store import BrainStore
    from tools.build_publisher_catalog import atomic_json
    root = 'https://publisher.example.com/'
    feed = root + 'rss.xml'
    index = root + 'sitemap.xml'
    catalog = tmp_path/'catalog.json'
    atomic_json(catalog, {'schema_version': 1, 'sites': {root: {'sources': [feed]}}})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG', str(catalog))
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text=f'User-agent: *\nAllow: /\nSitemap: {index}\n')
        if req.url.path == '/':
            return httpx.Response(200, text='<html><body>News</body></html>')
        if str(req.url) == feed:
            rows = ''.join(f'<item><title>News {i}</title><link>{root}news/{i}</link><pubDate>{date}</pubDate></item>'
                           for i, date in enumerate(('Sun, 06 Dec 2026 15:00:00 GMT', 'Fri, 04 Dec 2026 15:00:00 GMT')))
            return httpx.Response(200, text='<rss><channel>'+rows+'</channel></rss>')
        if str(req.url) == index:
            return httpx.Response(200, text='<sitemapindex>'+''.join(
                f'<sitemap><loc>{root}archive-{i}.xml</loc></sitemap>' for i in range(20))+'</sitemapindex>')
        return httpx.Response(200, text='<urlset/>')

    engine = NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(handler),
                        max_source_documents=12)
    result = await engine.scan(root, now=datetime(2026, 12, 6, 16, tzinfo=timezone.utc))
    assert {a.url for a in result.report.confirmed} == {root+'news/0'}
    assert not any('/archive-' in url for url in calls)
    assert result.report.incomplete and result.report.coverage_status == 'unverified'
    assert result.brain_saved
    assert any('Dated catalog cohort' in msg for msg in result.report.errors)


@pytest.mark.asyncio
async def test_robots_blocked_homepage_not_reported_as_parser_failure(tmp_path):
    import httpx
    from fats_news.engine import NewsEngine
    from fats_news.brain.store import BrainStore
    root = 'https://publisher.example.com/'
    calls = []
    def handler(req):
        calls.append(str(req.url))
        assert req.url.path == '/robots.txt'
        return httpx.Response(200, text='User-agent: *\nDisallow: /\n')
    engine = NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(handler))
    result = await engine.scan(root, now=datetime(2026,12,6,16,tzinfo=timezone.utc))
    assert result.report.status == 'robots_unavailable_or_restricted'
    assert result.report.incomplete and not result.report.confirmed
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_live_undated_sitemaps_get_balanced_article_verification(monkeypatch):
    import httpx
    from fats_news.core.client import HTTPClient
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.discovery.sources import discover_sources
    root = 'https://publisher.example.com/'
    first = root + 'latest_en_sitemap.xml'
    second = root + 'news-sitemap.xml'
    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    calls = []
    monkeypatch.setenv('FAST_NEWS_MAX_ARTICLE_REQUESTS', '4')

    def handler(req):
        calls.append(str(req.url))
        if str(req.url) in (first, second):
            stem = 'en' if str(req.url) == first else 'local'
            entries = []
            for i in range(10):
                url = root + f'{stem}/story-{i}'
                entry = f'<url><loc>{url}</loc>'
                if str(req.url) == second:
                    entry += '<news:news><news:title>Story</news:title><news:publication_date>2026-12-06</news:publication_date></news:news>'
                entries.append(entry+'</url>')
            return httpx.Response(200, text='<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">' + ''.join(entries) + '</urlset>')
        if req.url.path.startswith(('/en/', '/local/')):
            return httpx.Response(200, text='<html><head><meta property="og:type" content="article">'
                '<meta property="article:published_time" content="2026-12-06T15:00:00Z">'
                '</head><h1>Actual article</h1></html>')
        raise AssertionError(str(req.url))

    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [first, second], AccessPolicy(root, allowed=True),
            now=now, prefer_wordpress=True, reserve_recovery=True)
    assert sum('/en/story-' in url for url in calls) == 2
    assert sum('/local/story-' in url for url in calls) == 2
    assert all(o.kind.value == 'html_listing' and o.recent_articles == 2 for o in result.observations)
    assert any('structured article verification' in msg for msg in result.errors)


@pytest.mark.asyncio
async def test_feed_recovery_replays_with_original_parser_and_pagination(monkeypatch):
    import httpx
    from fats_news.core.client import HTTPClient
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.discovery.sources import discover_sources
    root = 'https://publisher.example.com/'
    feed = root+'rss.xml'
    article = root+'news/story'
    now = datetime(2026,12,6,16,tzinfo=timezone.utc)
    monkeypatch.setenv('FAST_NEWS_MAX_ARTICLE_REQUESTS','4')
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if str(req.url) == feed:
            return httpx.Response(200, text=f'<rss><channel><item><title>News</title><link>{article}</link></item></channel></rss>')
        if str(req.url) == article:
            return httpx.Response(200,text='<html><head><meta property="og:type" content="article">'
                '<meta property="article:published_time" content="2026-12-06T15:00:00Z">'
                '</head><h1>Actual article</h1></html>')
        raise AssertionError(str(req.url))
    for cold in (True, False):
        calls.clear()
        async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
            result = await discover_sources(client,[feed],AccessPolicy(root,allowed=True),
                now=now,follow_indexes=cold,prefer_wordpress=cold,reserve_recovery=cold)
        assert calls == [feed, article]
        assert result.observations[0].parser_id == 'rss'
        assert result.observations[0].recent_articles == 1
        assert any(a.published_at for a in result.articles)


def test_publication_date_only_and_shapes_are_not_literal():
    from tools.validate_publishers import publication_shape, unknown_date_reason
    article = {'metadata': {'publication_raw': ['2026-12-06']}}
    assert unknown_date_reason(article) == 'date_only_publication_field'
    assert publication_shape('2026-12-06') == '0000-00-00'
    assert publication_shape('٢٠٢٦/١٢/٠٦ ١٢:٣٠ م') == '0000/00/00 00:00 A'
    assert publication_shape('published 2026-12-06T15:00:00Z') == 'AAAAAAAAA 0000-00-00A00:00:00A'
