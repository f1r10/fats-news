"""Deterministic reproductions of the newly observed publisher failure classes."""
import asyncio
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient, ServerFailureBurst
from fats_news.core.coverage_budget import archive_partition
from fats_news.discovery.homepage import AccessPolicy, discover_homepage
from fats_news.discovery.sources import discover_sources, source_priority
from fats_news.engine import NewsEngine
from fats_news.parsers.html_publication import parse_listing_html
from fats_news.parsers.registry import ParserRegistry

ROOT = 'https://publisher.example/'
NOW = datetime(2026,12,5,12,tzinfo=timezone.utc)
STAMP = '2026-12-05T10:00:00Z'
OLD = '2026-12-03T10:00:00Z'


def news_xml():
    return '<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">' + ''.join(
        f'<url><loc>{ROOT}news/{i}</loc><news:news><news:publication_date>{d}</news:publication_date></news:news></url>'
        for i,d in enumerate((STAMP, OLD)))+'</urlset>'


def atom03(next_url=None):
    return '<feed xmlns="http://purl.org/atom/ns#"><title>Publisher</title>' + (
        f'<link rel="next" href="{next_url}"/>' if next_url else '') + f'''<entry><title>First article</title><link href="{ROOT}news/a"/><issued>{STAMP}</issued><modified>{OLD}</modified></entry><entry><link href="{ROOT}news/b"/><created>{STAMP}</created><modified>{STAMP}</modified></entry></feed>'''


def rdf(issued=True):
    return f'''<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/"><channel><title>Publisher</title></channel><item><title>Article A</title><link>{ROOT}news/a</link><dc:date>{OLD}</dc:date>{f'<dcterms:issued>{STAMP}</dcterms:issued>' if issued else ''}</item></rdf:RDF>'''


def test_atom03_uses_issued_not_created_or_modified():
    d=ParserRegistry().parse(atom03().encode(),ROOT)
    assert d.parser_id=='atom03'
    assert d.articles[0].published_at.isoformat()=='2026-12-05T10:00:00+00:00'
    assert d.articles[1].published_at is None


def test_rdf_dates_are_not_guessed():
    registry=ParserRegistry()
    a=registry.parse(rdf().encode(),ROOT).articles[0]
    assert a.published_at.isoformat()=='2026-12-05T10:00:00+00:00'
    b=registry.parse(rdf(False).encode(),ROOT).articles[0]
    assert b.published_at is None and b.metadata['feed_date_raw']==OLD


@pytest.mark.asyncio
async def test_rdf_verifies_item_date_from_article():
    calls=[]
    async def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/rss.rdf':
            return httpx.Response(200,text=rdf(False))
        return httpx.Response(200,text=f'<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="{STAMP}"></head><body><h1>Article A</h1></body></html>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'rss.rdf'],AccessPolicy(ROOT,allowed=True),now=NOW)
    assert calls==['/rss.rdf','/news/a']
    assert d.articles[0].published_at.isoformat()=='2026-12-05T10:00:00+00:00'


@pytest.mark.asyncio
async def test_atom03_follows_advertised_pagination():
    async def handler(req):
        body=atom03('/page2') if req.url.path=='/atom.xml' else atom03().replace('/news/a','/news/c')
        return httpx.Response(200,text=body)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'atom.xml'],AccessPolicy(ROOT,allowed=True),now=NOW)
    assert len(d.executed_urls)==2
    assert ROOT+'news/c' in {a.url for a in d.articles}


@pytest.mark.parametrize('path', ['articles-2026-12.xml','articles-202612.xml','sitemap.12.2026.xml','news/2026-December-1.xml','sitemap/2026W49.xml','articles-2026.xml?m=12&d=5'])
def test_temporal_archive_rank(path):
    p=archive_partition(ROOT+path)
    assert p and p[1]<=NOW<p[2]
    assert source_priority(ROOT+path,NOW,24)>source_priority(ROOT+'articles-2021.xml',NOW,24)


@pytest.mark.parametrize('fresh,optimized,expected_defer', [(False,True,True),(True,True,False),(False,False,False)])
@pytest.mark.asyncio
async def test_archives_deferred_only_provisionally(fresh, optimized, expected_defer):
    paths=['news.xml','posts-2026-12.xml']+[f'posts-{i}-01.xml' for i in range(2018,2025)]
    calls=[]
    async def handler(req):
        path=req.url.path.lstrip('/');calls.append(path)
        if path=='sitemap.xml':
            return httpx.Response(200,text='<sitemapindex>'+''.join(f'<sitemap><loc>{ROOT}{p}</loc>'+ (f'<lastmod>{STAMP}</lastmod>' if fresh and p.startswith('posts-20') else '')+'</sitemap>' for p in paths)+'</sitemapindex>')
        if path in ('news.xml','posts-2026-12.xml'):
            return httpx.Response(200,text=news_xml())
        return httpx.Response(200,text='<urlset/>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'sitemap.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,prefer_wordpress=optimized,max_sources=60)
    assert (len(calls)<len(paths)+1)==expected_defer
    assert d.truncated==expected_defer
    if expected_defer:
        assert any('temporal sibling' in e for e in d.errors)
    assert len(d.edges)==len(paths)


@pytest.mark.asyncio
async def test_555_stops_queued_requests():
    calls=[]
    async def handler(req):
        calls.append(req.url.path)
        return httpx.Response(555)
    async with HTTPClient(transport=httpx.MockTransport(handler),per_host_concurrency=1) as c:
        results=await asyncio.gather(*(c.get(ROOT+str(i)) for i in range(20)),return_exceptions=True)
        assert c.server_failure_seen
    assert len(calls)==3
    assert sum(isinstance(r,ServerFailureBurst) for r in results)==17


@pytest.mark.asyncio
async def test_empty_initial_strategy_not_saved(tmp_path):
    async def handler(req):
        if req.url.path=='/robots.txt':
            return httpx.Response(200,text=f'User-agent: *\nSitemap: {ROOT}feed.xml')
        if req.url.path=='/feed.xml':
            return httpx.Response(200,text='<rss><channel><title>No current items</title></channel></rss>')
        return httpx.Response(200,text='<html></html>')
    db=BrainStore(tmp_path/'brain.sqlite3')
    r=await NewsEngine(brain=db,transport=httpx.MockTransport(handler)).scan(ROOT,now=NOW)
    assert not r.brain_saved and db.load(ROOT) is None


def test_itemlist_explicit_publication_and_ownership():
    entries=[{'@type':'ListItem','item':{'@type':'NewsArticle','url':ROOT+f'news/{i}','headline':'News item','datePublished':STAMP}} for i in (1,2)]
    entries += [{'@type':'ListItem','item':{'@type':'NewsArticle','url':'https://unrelated.example/a','headline':'Other','datePublished':STAMP}}, {'@type':'ListItem','item':{'@type':'NewsArticle','url':ROOT+'news/3','headline':'Updated only','dateModified':STAMP}}]
    body=('<html><script type="application/ld+json">'+json.dumps({'@type':'ItemList','itemListElement':entries})+'</script></html>').encode()
    actual=parse_listing_html(body,ROOT)
    assert {a.url for a in actual}=={ROOT+'news/1',ROOT+'news/2'}
    assert all(a.published_at for a in actual)


@pytest.mark.asyncio
async def test_opaque_feed_path_in_declared_directory():
    async def handler(req):
        body={'/robots.txt':'User-agent: *\nDisallow:', '/':'<html><a href="/info/rss">RSS feeds</a></html>', '/info/rss':'<html><a href="/rss/news">News</a></html>'}.get(req.url.path,'')
        return httpx.Response(200,text=body)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_homepage(c,ROOT)
    assert ROOT+'rss/news' in d.candidate_urls


def test_acceptance_diagnostics_include_exact_urls_and_dates():
    path=Path(__file__).resolve().parents[1]/'tools'/'acceptance_live.py'
    spec=importlib.util.spec_from_file_location('acceptance_live_round4',path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    r=mod.compare({ROOT+'a':NOW,ROOT+'b':NOW},{ROOT+'a':datetime.fromisoformat(STAMP),ROOT+'c':NOW})
    assert r['missing_urls']==[ROOT+'b'] and r['extra_urls']==[ROOT+'c']
    assert r['date_conflicts']==1 and r['date_conflict_details'][0]['url']==ROOT+'a'

@pytest.mark.asyncio
async def test_repeated_invalid_family_defers_siblings_not_independent_sources():
    paths=[f'articles-2026.xml?m=12&d={i}' for i in range(1,14)]+['independent.xml']
    calls=[]
    async def handler(req):
        path=str(req.url).removeprefix(ROOT);calls.append(path)
        if path=='sitemap.xml':
            return httpx.Response(200,text='<sitemapindex>'+''.join(f'<sitemap><loc>{ROOT}{p.replace("&","&amp;")}</loc></sitemap>' for p in paths)+'</sitemapindex>')
        if path=='independent.xml':
            return httpx.Response(200,text=news_xml())
        return httpx.Response(200,text='<not-xml')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'sitemap.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,prefer_wordpress=True,max_sources=60)
    assert len(calls)<len(paths)+1
    assert 'independent.xml' in calls
    assert d.truncated and any('invalid XML families' in e for e in d.errors)
    assert len(d.edges)==len(paths)


@pytest.mark.asyncio
async def test_expensive_numbered_archives_defer_before_hard_limit():
    paths=['news.xml']+[f'news/sitemap{i}.xml' for i in range(1,12)]
    calls=[]
    big='<urlset><!--' + ('x'*600000) + '--></urlset>'
    async def handler(req):
        path=req.url.path.lstrip('/');calls.append(path)
        if path=='sitemap.xml':
            return httpx.Response(200,text='<sitemapindex>'+''.join(f'<sitemap><loc>{ROOT}{p}</loc></sitemap>' for p in paths)+'</sitemapindex>')
        return httpx.Response(200,text=news_xml() if path=='news.xml' else big)
    async with HTTPClient(transport=httpx.MockTransport(handler),max_total_bytes=4*1024*1024) as c:
        d=await discover_sources(c,[ROOT+'sitemap.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,prefer_wordpress=True,max_sources=60)
        assert not c.resource_limited
    assert len(calls)<len(paths)+1
    assert d.truncated and any('expensive ordinary sitemap' in e for e in d.errors)


def test_date_conflict_keeps_source_evidence_across_merge():
    from fats_news.core.models import Article
    from fats_news.parsers.merge import merge_articles
    a=Article(ROOT+'a',published_at=NOW,metadata={'source_document':ROOT+'feed1.xml','publication_field':'pubDate'})
    b=Article(ROOT+'a',published_at=datetime.fromisoformat(STAMP),metadata={'source_document':ROOT+'feed2.xml','publication_field':'published'})
    merged=merge_articles([a,b])[0]
    again=merge_articles([merged,a])[0]
    assert again.published_at is None
    assert len(again.metadata['publication_evidence'])==2
    assert {e['source_document'] for e in again.metadata['publication_evidence']}=={ROOT+'feed1.xml',ROOT+'feed2.xml'}


def test_date_only_lastmod_ranks_but_never_confirms_article():
    d=ParserRegistry().parse(f'<urlset><url><loc>{ROOT}news/a</loc><lastmod>2026-12-05</lastmod></url></urlset>'.encode(),ROOT)
    assert d.articles==[]
    assert d.lastmods[ROOT+'news/a']==datetime(2026,12,5,tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_server_burst_never_saves_partial_strategy(tmp_path):
    paths=['news.xml','a.xml','b.xml','c.xml','d.xml']
    async def handler(req):
        p=req.url.path.lstrip('/')
        if p=='robots.txt':
            return httpx.Response(200,text=f'User-agent: *\nSitemap: {ROOT}sitemap.xml')
        if p=='':
            return httpx.Response(200,text='<html></html>')
        if p=='sitemap.xml':
            return httpx.Response(200,text='<sitemapindex>'+''.join(f'<sitemap><loc>{ROOT}{x}</loc></sitemap>' for x in paths)+'</sitemapindex>')
        if p=='news.xml':
            return httpx.Response(200,text=news_xml())
        return httpx.Response(555)
    db=BrainStore(tmp_path/'brain.sqlite3')
    r=await NewsEngine(brain=db,transport=httpx.MockTransport(handler)).scan(ROOT,now=NOW)
    assert len(r.report.confirmed)==1
    assert r.report.status=='server_unavailable' and r.report.incomplete
    assert not r.brain_saved and db.load(ROOT) is None
