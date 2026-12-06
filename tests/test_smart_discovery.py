from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.discovery.homepage import discover_homepage
from fats_news.discovery.sources import discover_sources
from fats_news.parsers.dates import parse_publication_date
from fats_news.parsers.html_publication import parse_listing_html
from fats_news.parsers.registry import ParserRegistry, UnsupportedDocument
from tools.validate_publishers import write_diagnostics, connect, record, failure_row, main

ROOT = 'https://publisher.test/'
NOW = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
EXPECTED = datetime(2026, 12, 5, 12, 50, tzinfo=timezone.utc)


@pytest.mark.parametrize('raw', ['16:50 05.12.2026', '05.12.2026 16:50', '5 dekabr 2026, 16:50',
                                 '5 декабря 2026 16:50', '5 Aralık 2026 16:50'])
def test_local_formats_require_config(raw):
    assert parse_publication_date(raw) is None
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Baku')) == EXPECTED


@pytest.mark.parametrize('raw', ['5 декабря 2026 16:50 (UTC +04:00)', '5 dekabr 2026, 16:50 +0400',
                                 '16:50 05.12.2026 +04:00'])
def test_explicit_display_offset(raw):
    assert parse_publication_date(raw) == EXPECTED


@pytest.mark.parametrize('raw', ['05.12.2026', '16:50', '5 dekabr', '5 dekabr 2026',
                                 '31.02.2026 12:00', '5 dekabr 2026, 28:00', '16:50 05.12.2026 +25:00'])
def test_never_invent_missing_timestamp(raw):
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Baku')) is None


def test_timezone_shared_with_rss_and_custom_json(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES', '{"publisher.test":"Asia/Baku"}')
    rss = b'<rss><channel><item><link>/news/1</link><title>News</title><pubDate>16:50 05.12.2026</pubDate></item></channel></rss>'
    assert ParserRegistry().parse(rss, ROOT+'feed.xml').articles[0].published_at == EXPECTED
    rows = [{'publishUrl': f'/news/{i}', 'publishTime': '2026-12-05 16:50:00', 'title': f'News {i}'} for i in range(3)]
    doc = ParserRegistry().parse(json.dumps({'datasource': rows}).encode(), ROOT+'list.json', allow_custom_json=True)
    assert len(doc.articles) == 3 and all(a.published_at == EXPECTED for a in doc.articles)
    monkeypatch.delenv('FAST_NEWS_SITE_TIMEZONES')
    with pytest.raises(UnsupportedDocument):
        ParserRegistry().parse(json.dumps({'datasource': rows}).encode(), ROOT+'list.json', allow_custom_json=True)


def test_rss_timezone_not_shared_with_external_article(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES', '{"publisher.test":"Asia/Baku"}')
    rss = b'<rss><channel><item><link>https://other.test/news/1</link><pubDate>16:50 05.12.2026</pubDate></item></channel></rss>'
    assert ParserRegistry().parse(rss, ROOT+'feed.xml').articles[0].published_at is None


def test_repeated_cards_and_headline_links(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES', '{"publisher.test":"Asia/Baku"}')
    markup = '''<html><main>
      <div class="news-box"><a href="/category">Category label</a><h2><a href="/news/1">First actual headline</a></h2><span class="tarix">16:50 05.12.2026</span></div>
      <a href="/news/2"><h2>Second actual headline</h2><time>5 dekabr 2026, 16:50</time></a>
      <div class="news-box"><h2><a href="/news/3">Third actual headline</a></h2><div class="updated"><time>5 dekabr 2026, 16:50</time></div></div>
    </main></html>'''
    articles = parse_listing_html(markup.encode('utf-8'), ROOT)
    assert {a.url for a in articles} == {ROOT+'news/1', ROOT+'news/2'}
    assert all(a.published_at == EXPECTED for a in articles)


@pytest.mark.asyncio
@pytest.mark.parametrize('advertisement', ['html', 'header', 'query'])
async def test_wordpress_discovery_uses_compact_advertised_api(advertisement):
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        if str(req.url) == ROOT:
            root = '/?rest_route=/' if advertisement == 'query' else '/wp-json/'
            if advertisement == 'header':
                return httpx.Response(200, text='<html></html>', headers={'Link': '<'+ROOT+'wp-json/>; rel="https://api.w.org/"'})
            return httpx.Response(200, text=f'<html><head><link rel="https://api.w.org/" href="{root}"></head></html>')
        if '/wp-json/wp/v2/posts' in req.url.path or req.url.params.get('rest_route') == '/wp/v2/posts':
            assert req.url.params['_fields'] == 'id,date_gmt,link,title'
            return httpx.Response(200, json=[{'id':1,'date_gmt':'2026-12-05T12:50:00','link':ROOT+'news/1','title':{'rendered':'News'}}], headers={'X-WP-TotalPages':'1'})
        pytest.fail('unexpected request '+str(req.url))
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        home = await discover_homepage(client, ROOT)
        assert len(home.candidate_urls) == 1
        result = await discover_sources(client, home.candidate_urls, home.policy, hours=24, now=NOW)
    assert len(calls) == 3 and len(result.articles) == 1
    assert result.articles[0].published_at == EXPECTED


@pytest.mark.asyncio
async def test_cms_hints_do_not_grant_external_or_robots_access():
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nDisallow: /engine/\nDisallow: /wp-json/\n'+ROOT+'sitemap_az.xml\nhttps://other.test/sitemap.xml')
        return httpx.Response(200, text='<html><head><meta name="generator" content="DataLife Engine"><link rel="https://api.w.org/" href="/wp-json/"><link rel="https://api.w.org/" href="https://other.test/wp-json/"></head><body><a href="/engine/rss.php">RSS</a></body></html>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        home=await discover_homepage(client, ROOT)
    assert len(calls)==2
    assert home.candidate_urls==[ROOT+'sitemap_az.xml']
    assert any('other.test' in u for u in home.policy.external_source_hints)


@pytest.mark.asyncio
async def test_dle_fingerprint_adds_one_candidate():
    def handler(req):
        if req.url.path == '/robots.txt':return httpx.Response(404)
        return httpx.Response(200, text='<html><head><meta name="generator" content="DataLife Engine"></head></html>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        home=await discover_homepage(client, ROOT)
    assert ROOT+'engine/rss.php' in home.candidate_urls
    assert len(home.candidate_urls)==6


def test_diagnostics_store_only_source_evidence(tmp_path):
    write_diagnostics(tmp_path, "https://publisher.example.com/", 24, {'report': {'status':'extraction_failure', 'articles':[{'url':ROOT+'private-article','title':'private-title','date_status':'UNKNOWN_DATE'}],
        'source_trace':[{'url':ROOT+'rss.xml','http_status':404}], 'errors':['missing endpoint']}})
    path=tmp_path/'publisher.example.com.24h.json'
    data=json.loads(path.read_text())
    assert data['counts']=={'UNKNOWN_DATE':1} and data['sources'][0]['http_status']==404
    assert 'private-title' not in path.read_text() and 'private-article' not in path.read_text()


def test_retry_filter_only_selected_status(tmp_path, monkeypatch):
    roots=['https://first.example/','https://second.example/','https://third.example/']
    catalog=tmp_path/'catalog.json'; catalog.write_text(json.dumps({'schema_version':1,'queue':roots,'sites':{u:{'sources':[]} for u in roots}}))
    journal=tmp_path/'journal.sqlite3'; db=connect(journal)
    record(db,failure_row(roots[0],24,'extraction_failure',1)); record(db,failure_row(roots[1],24,'access_denied',1)); db.close()
    calls=[]
    def scan(url,args):
        calls.append(url); return failure_row(url,24,'extraction_failure',1)
    monkeypatch.setattr('tools.validate_publishers.scan_one',scan)
    assert main(['--catalog',str(catalog),'--journal',str(journal),'--confirm-authorized','--retry-empty','--retry-status','extraction_failure'])==0
    assert calls==[roots[0]]


def test_validation_subset_and_baseline_compare(tmp_path, monkeypatch, capsys):
    from tools.validate_publishers import compare_journal, select_queue
    roots = ['https://first.example/', 'https://second.example/', 'https://third.example/']
    assert select_queue(roots, ['second.example', 'first.example', 'second.example']) == [roots[1], roots[0]]
    with pytest.raises(ValueError):
        select_queue(roots, ['unlisted.example'])
    catalog = tmp_path / 'catalog.json'
    catalog.write_text(json.dumps({'schema_version': 1, 'queue': roots,
                                   'sites': {u: {'sources': []} for u in roots}}))
    baseline = tmp_path / 'baseline.sqlite3'
    current = tmp_path / 'current.sqlite3'
    db = connect(baseline)
    record(db, failure_row(roots[0], 24, 'resource_limit', 10))
    db.close()
    calls = []

    def scan(url, args):
        calls.append(url)
        row = list(failure_row(url, 24, 'complete', 2))
        row[5] = 4
        row[10] = 3
        return tuple(row)

    monkeypatch.setattr('tools.validate_publishers.scan_one', scan)
    assert main(['--catalog', str(catalog), '--journal', str(current),
                 '--baseline-journal', str(baseline), '--site', 'first.example',
                 '--confirm-authorized']) == 0
    assert calls == [roots[0]]
    db = connect(current)
    report = compare_journal(db, baseline, roots, 24)
    db.close()
    assert report['paired_publishers'] == 1
    assert report['newly_returning_news'] == 1
    assert report['baseline_resource_limits'] == 1
    assert report['current_resource_limits'] == 0
    assert report['median_observed_speedup'] == 5
    assert report['recall_measured'] is False
    assert '"comparison"' in capsys.readouterr().out
