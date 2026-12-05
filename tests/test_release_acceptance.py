"""Offline acceptance matrix. Ground truth is known independently of discovery.
Run `pytest -q -s tests/test_release_acceptance.py` for measured timings.
The network is exclusively httpx.MockTransport; no publisher is contacted.
"""
from datetime import datetime, timezone
from statistics import median
import json

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient
from fats_news.core.models import ScanMode
from fats_news.discovery.homepage import AccessPolicy, discover_homepage
from fats_news.discovery.sources import discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.merge import merge_articles
from fats_news.parsers.registry import ParserRegistry, UnsupportedDocument

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
ROOT = "https://acceptance.example/"
REMOTE = "https://feeds.acceptance.example/"
RECENT = "2026-12-05T10:00:00Z"
OLD = "2026-12-03T10:00:00Z"


def rss(ids, next_url=None, old=()):
    next_link = f'<atom:link rel="next" href="{next_url}"/>' if next_url else ""
    items = "".join(f"<item><title>Article {i}</title><link>{ROOT}news/{i}</link><pubDate>{'Thu, 03 Dec' if i in old else 'Sat, 05 Dec'} 2026 10:00:00 GMT</pubDate></item>" for i in ids)
    return f'<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>News</title>{next_link}{items}</channel></rss>'


def api(ids, next_url=None, old=()):
    return {"jsonapi":{"version":"1.1"}, "data":[{"type":"articles", "id":str(i), "attributes":{"url":ROOT+f"news/{i}", "title":f"Article {i}", "datePublished": OLD if i in old else RECENT}, "links":{"self":ROOT+f"api/articles/{i}"}} for i in ids], "links":{"next":{"href":next_url} if next_url else None}}


def listing(ids, next_url=None, old=()):
    cards = ''.join(f'<article><h2><a href="/news/{i}">An article with title {i}</a></h2><time datetime="{OLD if i in old else RECENT}">10:00</time></article>' for i in ids)
    nav = f'<a rel="next" href="{next_url}">Next</a>' if next_url else ''
    return f'<html><body>{cards}{nav}</body></html>'


def newsmap(ids, old=()):
    rows = ''.join(f'<url><loc>{ROOT}news/{i}</loc><news:news><news:publication_date>{OLD if i in old else RECENT}</news:publication_date><news:title>Article {i}</news:title></news:news></url>' for i in ids)
    return '<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'+rows+'</urlset>'


def make_site(kind):
    pages = {ROOT+'robots.txt': 'User-agent: *\nDisallow:\n', ROOT: '<html>News portal</html>'}
    expected = set(range(1,7))
    if kind == 'rss':
        pages[ROOT] = '<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>'
        pages[ROOT+'rss.xml'] = rss([1,2,3,4,5,6,7], old=(7,))
    elif kind == 'multilingual':
        children = ['news-az.xml', 'news-en.xml', 'news-fr.xml'] + [f'archive-{i}.xml' for i in range(24)]
        pages[ROOT+'robots.txt'] += f'Sitemap: {ROOT}index.xml\n'
        pages[ROOT+'index.xml'] = '<sitemapindex>'+''.join(f'<sitemap><loc>{ROOT}{i}</loc></sitemap>' for i in children)+'</sitemapindex>'
        for i, lang in enumerate(('az','en','fr')):
            pages[ROOT+f'news-{lang}.xml'] = newsmap([2*i+1, 2*i+2, 7], old=(7,))
        for i in range(24):
            pages[ROOT+f'archive-{i}.xml'] = '<urlset/>'
    elif kind == 'api':
        pages[ROOT] = '<html><head><link rel="alternate" type="application/vnd.api+json" href="/api/articles"></head></html>'
        pages[ROOT+'api/articles'] = api([1,2,3], '/api/articles?page=2')
        pages[ROOT+'api/articles?page=2'] = api([3,4,5,6,7], old=(7,))
    elif kind == 'high_volume':
        expected = set(range(1,1501))
        pages[ROOT] = '<html><head><link rel="alternate" type="application/vnd.api+json" href="/api/articles"></head></html>'
        pages[ROOT+'api/articles'] = api(range(1,751), '/api/articles?page=2')
        pages[ROOT+'api/articles?page=2'] = api(range(750,1502), old=(1501,))
    elif kind == 'directory':
        pages[ROOT] = '<html><a href="/info/rss/">RSS feeds</a></html>'
        pages[ROOT+'info/rss/'] = '<html><a href="/feeds/general.xml">General</a><a href="/feeds/local.xml">Local</a></html>'
        pages[ROOT+'feeds/general.xml'] = rss([1,2,3,4])
        pages[ROOT+'feeds/local.xml'] = rss([4,5,6,7], old=(7,))
    elif kind == 'federation':
        pages[ROOT] = '<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>'
        pages[ROOT+'rss.xml'] = rss([1,2,3])
        pages[REMOTE+'robots.txt'] = 'User-agent: *\nDisallow:\n'
        pages[REMOTE+'news.xml'] = rss([3,4], REMOTE+'page2.xml')
        pages[REMOTE+'page2.xml'] = rss([5,6,7], old=(7,))
    elif kind == 'html':
        pages[ROOT] = '<html><a href="/latest-news">Latest news</a></html>'
        pages[ROOT+'latest-news'] = listing([1,2,3], '/latest-news?page=2')
        pages[ROOT+'latest-news?page=2'] = listing([3,4,5,6,7], old=(7,))
    else:
        raise AssertionError(kind)
    return pages, {ROOT+f'news/{i}':datetime(2026,12,5,10,tzinfo=timezone.utc) for i in expected}


class Site:
    def __init__(self,pages):
        self.pages=pages
        self.calls=[]
    async def handle(self, request):
        url=str(request.url)
        self.calls.append(url)
        if url not in self.pages:
            return httpx.Response(404)
        body=self.pages[url]
        if isinstance(body,dict):
            return httpx.Response(200,json=body,headers={'content-type':'application/vnd.api+json'})
        return httpx.Response(200,text=body,headers={'content-type':'text/html' if body.startswith('<html') else 'application/xml'})
    def engine(self,path,**kwargs):
        return NewsEngine(brain=BrainStore(path),transport=httpx.MockTransport(self.handle),**kwargs)


@pytest.mark.asyncio
async def test_acceptance_matrix(tmp_path, monkeypatch):
    rows=[]
    for kind in ('rss','multilingual','api','directory','federation','html','high_volume'):
        pages, truth=make_site(kind)
        site=Site(pages)
        db=tmp_path/f'{kind}.sqlite3'
        monkeypatch.setenv('FAST_NEWS_AUTHORIZED_SOURCES',json.dumps({ROOT:[REMOTE+'news.xml']} if kind=='federation' else {}))
        cold=await site.engine(db).scan(ROOT,now=NOW)
        assert cold.brain_saved, (kind,cold.report.errors,cold.reasons)
        reference=await site.engine(tmp_path/f'{kind}-reference.sqlite3').scan(ROOT,now=NOW,force_cold=True,no_learn=True)
        profile=site.engine(db).brain.load(ROOT)
        fasts=[await site.engine(db).scan(ROOT,now=NOW,no_learn=True) for _ in range(3)]
        for phase, result in [('COLD',cold),('REFERENCE',reference)]+[('FAST',f) for f in fasts]:
            actual={a.url:a.published_at for a in result.report.confirmed}
            assert actual == truth,(kind,phase,actual,truth,result.report.errors,result.reasons)
            assert result.report.coverage_status == 'unverified', (kind,phase)
        assert all(f.report.mode == ScanMode.FAST for f in fasts),(kind, [f.reasons for f in fasts])
        assert all(not f.brain_saved for f in fasts)
        assert site.engine(db).brain.load(ROOT)==profile
        c=cold.report.metrics
        f=fasts[0].report.metrics
        warm_ms=median(x.report.metrics.duration_ms for x in fasts)
        rows.append({'fixture':kind,'known_urls':len(truth),'recall':1.0,'cold_requests':c.http_requests,'fast_requests':f.http_requests,'cold_bytes':c.downloaded_bytes,'fast_bytes':f.downloaded_bytes,'cold_ms':round(c.duration_ms,3),'fast_median_ms':round(warm_ms,3),'speedup':round(c.duration_ms/warm_ms,3)})
    print('\nOFFLINE ACCEPTANCE '+json.dumps({'cases':rows,'median_speedup':median(r['speedup'] for r in rows),'all_exact':True,'live_network':False},indent=2))


@pytest.mark.asyncio
async def test_directory_external_hints_never_fetch_unapproved_hosts():
    site=Site({ROOT+'robots.txt':'User-agent: *\nDisallow:\n', ROOT:'<html><a href="/info/rss/">RSS feeds</a></html>',ROOT+'info/rss/':'<html><a href="https://feeds.other.example/mrss/pages/latest">RSS latest</a><a href="/feeds/local.xml">Local</a></html>'})
    async with HTTPClient(transport=httpx.MockTransport(site.handle)) as client:
        result=await discover_homepage(client,ROOT)
    assert result.candidate_urls == [ROOT+'feeds/local.xml']
    assert 'https://feeds.other.example/mrss/pages/latest' in result.policy.external_source_hints
    assert all(url.startswith(ROOT) for url in site.calls)


@pytest.mark.asyncio
async def test_api_pagination_redirect_depth_and_parser_change(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_MAX_PAGINATION_DEPTH','1')
    pages={ROOT+'api':api([1],'/alias2'),ROOT+'page2':api([2],'/page3'),ROOT+'page3':api([3])}
    site=Site(pages)
    async def redirect(request):
        if request.url.path=='/alias2':
            site.calls.append(str(request.url))
            return httpx.Response(302,headers={'Location':'/page2'})
        return await site.handle(request)
    async with HTTPClient(transport=httpx.MockTransport(redirect)) as client:
        result=await discover_sources(client,[ROOT+'api'],AccessPolicy(ROOT,allowed=True),now=NOW)
    assert {a.url for a in result.articles}=={ROOT+'news/1',ROOT+'news/2'}
    assert result.pagination_incomplete and ROOT+'page3' not in site.calls
    site=Site({ROOT+'api':api([1],'/page2'),ROOT+'page2':rss([2])})
    async with HTTPClient(transport=httpx.MockTransport(site.handle)) as client:
        result=await discover_sources(client,[ROOT+'api'],AccessPolicy(ROOT,allowed=True),now=NOW)
    assert [a.url for a in result.articles]==[ROOT+'news/1']
    assert result.pagination_incomplete


def test_api_schema_and_date_integrity():
    registry=ParserRegistry()
    payload=api([1])
    payload['data'][0]['attributes']['date_published']=OLD
    doc=registry.parse(json.dumps(payload).encode(),ROOT+'api')
    assert doc.articles[0].published_at is None
    assert doc.articles[0].metadata['publication_conflict']
    assert merge_articles(doc.articles+registry.parse(json.dumps(api([1])).encode(),ROOT+'api').articles)[0].published_at is None
    with pytest.raises(UnsupportedDocument):
        registry.parse(b'{"data":[{"title":"Not a known schema"}]}',ROOT+'api')
    del payload['data'][0]['attributes']['url']
    with pytest.raises(UnsupportedDocument):
        registry.parse(json.dumps(payload).encode(),ROOT+'api')


@pytest.mark.asyncio
async def test_negative_acceptance_matrix(tmp_path, monkeypatch):
    monkeypatch.setenv('FAST_NEWS_AUTHORIZED_SOURCES','{}')
    for status in ('access_denied','rate_limited','resource_limit'):
        # Distinct publisher host and DB per scenario, so cooldowns cannot
        # contaminate independent cases. No live HTTP is possible here.
        root=ROOT.replace('acceptance.example',status.replace('_','-')+'.example')
        feed=rss([1],'/page2').replace(ROOT,root)
        calls=[]
        async def handler(request):
            url=str(request.url);calls.append(url)
            if request.url.path=='/robots.txt':
                return httpx.Response(200,text=f'User-agent: *\nDisallow:\nSitemap: {root}feed.xml')
            if request.url.path=='/':
                return httpx.Response(200,text='<html>News</html>')
            if request.url.path=='/feed.xml':
                return httpx.Response(200,text=feed)
            if request.url.path=='/page2':
                return httpx.Response(403 if status=='access_denied' else 429,headers={'Retry-After':'60'} if status=='rate_limited' else {})
            raise AssertionError(url)
        brain=BrainStore(tmp_path/f'{status}.sqlite3')
        options={'max_requests':3} if status=='resource_limit' else {}
        result=await NewsEngine(brain=brain,transport=httpx.MockTransport(handler),**options).scan(root,now=NOW)
        assert result.report.status==status,(status,result.report.status,result.report.errors)
        assert result.report.incomplete and not result.brain_saved
        assert {a.url for a in result.report.confirmed}=={root+'news/1'}
        assert brain.load(root) is None
        if status=='resource_limit':
            assert len(calls)==3
