"""Regressions for observed round-four scheduling, coverage and date risks."""
import gzip
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fats_news.brain.models import SiteProfile, URLPattern
from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient
from fats_news.core.models import Article, SourceKind
from fats_news.discovery.article_candidates import rank_candidates
from fats_news.discovery.articles import ArticleRequestBudget, extract_articles, resolve_publication_conflicts
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles

ROOT = 'https://publisher.example/'
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
DATE = NOW - timedelta(hours=2)
OTHER = DATE - timedelta(hours=1)


def article_html(date=DATE, extra=''):
    return (f'<html><head><meta property="og:type" content="article">'
            f'<meta property="article:published_time" content="{date.isoformat()}">{extra}'
            '</head><body><h1>Article headline here</h1>'
            '<a href="/news/related-article">Related article headline</a></body></html>')


def news_xml():
    return (f'<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url>'
            f'<loc>{ROOT}news/a</loc><news:news><news:publication_date>{DATE.isoformat()}</news:publication_date>'
            '</news:news></url></urlset>')


@pytest.mark.asyncio
@pytest.mark.parametrize('compressed', [False, True])
async def test_old_archive_soft_ceiling_does_not_consume_fallback(compressed):
    suffix = '.xml.gz' if compressed else '.xml'
    old = 'articles-2021-01' + suffix
    payload = b'<urlset><!--' + b'x' * (7 * 1024 * 1024) + b'--></urlset>'
    if compressed:
        payload = gzip.compress(payload)
    calls = []
    async def handler(req):
        path = req.url.path.lstrip('/')
        calls.append(path)
        if path == 'sitemap.xml':
            return httpx.Response(200, text=f'<sitemapindex><sitemap><loc>{ROOT}{old}</loc></sitemap></sitemapindex>')
        if path == old:
            return httpx.Response(200, content=payload)
        return httpx.Response(200, text=article_html())
    async with HTTPClient(transport=httpx.MockTransport(handler), max_total_bytes=8*1024*1024) as client:
        d = await discover_sources(client, [ROOT+'sitemap.xml'], AccessPolicy(ROOT, allowed=True), now=NOW, prefer_wordpress=True)
        assert d.truncated and not client.resource_limited
        assert any('SourceExpansionDeferred' in (o.error or '') for o in d.observations)
        assert client.metrics.downloaded_bytes < 7*1024*1024
        # A later fallback request remains possible; the discretionary scope
        # cannot leak into independent requests or hide a hard limit.
        assert (await client.get(ROOT+'news/a')).status_code == 200
    assert calls == ['sitemap.xml', old, 'news/a']


@pytest.mark.asyncio
async def test_current_partition_and_independent_feed_not_subject_to_old_archive_ceiling():
    current='articles-2026-December-1.xml'
    payload = news_xml().replace('</urlset>', '<!--' + 'x'*(7*1024*1024) + '--></urlset>')
    async def handler(req):
        if req.url.path == '/sitemap.xml':
            return httpx.Response(200,text=f'<sitemapindex><sitemap><loc>{ROOT}{current}</loc></sitemap></sitemapindex>')
        return httpx.Response(200,text=payload)
    async with HTTPClient(transport=httpx.MockTransport(handler),max_total_bytes=8*1024*1024) as c:
        d=await discover_sources(c,[ROOT+'sitemap.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,prefer_wordpress=True)
        assert not c.resource_limited
    assert len(d.articles)==1 and d.articles[0].published_at==DATE


@pytest.mark.asyncio
async def test_broad_reference_does_not_use_archive_soft_ceiling():
    payload=b'<urlset><!--'+b'x'*(7*1024*1024)+b'--></urlset>'
    async def handler(req):
        return httpx.Response(200,content=payload)
    async with HTTPClient(transport=httpx.MockTransport(handler),max_total_bytes=8*1024*1024) as c:
        d=await discover_sources(c,[ROOT+'archive-2021.xml'],AccessPolicy(ROOT,allowed=True),now=NOW)
        assert c.metrics.downloaded_bytes > 6*1024*1024 and not c.resource_limited
    assert d.observations[0].success


@pytest.mark.asyncio
async def test_independent_root_before_high_ranked_archive_descendant():
    calls=[]
    async def handler(req):
        path=req.url.path.lstrip('/');calls.append(path)
        if path=='sitemap-index.xml':
            return httpx.Response(200,text=f'<sitemapindex><sitemap><loc>{ROOT}news-2026-12.xml</loc></sitemap></sitemapindex>')
        return httpx.Response(200,text=news_xml())
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        await discover_sources(c,[ROOT+'sitemap-index.xml',ROOT+'opaque.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,workers=1,prefer_wordpress=True)
    assert calls==['sitemap-index.xml','opaque.xml','news-2026-12.xml']


def profile_for_sections():
    return SiteProfile(site_url=ROOT,url_patterns=tuple(
        URLPattern(segments=('='+section,':numeric_id'),support=support)
        for section,support in [('politics',100),('business',8),('society',4)]))


def test_diversity_preserves_repeated_minor_sections():
    profile=profile_for_sections()
    urls=[ROOT+f'{section}/{i}' for section,n in [('politics',40),('business',8),('society',8)] for i in range(n)]
    chosen=rank_candidates(urls,profile,limit=12)
    assert len(chosen)==12
    assert {u.split('/')[3] for u in chosen}=={'politics','business','society'}


@pytest.mark.asyncio
async def test_shared_budget_exploration_uses_actual_slots():
    profile=profile_for_sections()
    urls=[ROOT+f'politics/{i}' for i in range(40)]+[ROOT+'new-section/one']
    requested=[]
    async def handler(req):
        requested.append(str(req.url));return httpx.Response(200,text=article_html())
    budget=ArticleRequestBudget(5)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        await extract_articles(c,AccessPolicy(ROOT,allowed=True),profile,urls,max_candidates=5,request_budget=budget)
    assert len(requested)==5 and ROOT+'new-section/one' in requested and budget.remaining==0


@pytest.mark.asyncio
async def test_shared_budget_filters_seen_before_ranking():
    profile=profile_for_sections()
    urls=[ROOT+f'politics/{i}' for i in range(20)]+[ROOT+'new-section/one']
    budget=ArticleRequestBudget(5,seen=set(urls[:17]))
    async with HTTPClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,text=article_html()))) as c:
        result=await extract_articles(c,AccessPolicy(ROOT,allowed=True),profile,urls,max_candidates=5,request_budget=budget)
    assert set(result.attempted_urls)==set(urls[17:]) and budget.remaining==1


def conflict(url=ROOT+'news/a', dates=(DATE,OTHER)):
    return merge_articles([Article(url=url,published_at=d,metadata={'source_document':ROOT+'map.xml','publication_field':'news:publication_date'}) for d in dates])[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['match','third','contradiction','redirect','denied'])
async def test_conflict_requires_explicit_same_url_corroboration(scenario):
    calls=[]
    async def handler(req):
        calls.append(str(req.url))
        if scenario=='denied':
            return httpx.Response(403)
        if scenario=='redirect' and req.url.path=='/news/a':
            return httpx.Response(302,headers={'Location':'/news/b'})
        extra=f'<meta property="article:published_time" content="{OTHER.isoformat()}">' if scenario=='contradiction' else ''
        return httpx.Response(200,text=article_html(DATE-timedelta(minutes=2) if scenario=='third' else DATE,extra))
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        rows,errors=await resolve_publication_conflicts(c,AccessPolicy(ROOT,allowed=True),SiteProfile(site_url=ROOT),[conflict()],checked_at=NOW,hours=24)
        assert c.article_request_budget.remaining==39
    row=classify_articles(rows,now=NOW,hours=24)[0]
    if scenario=='match':
        assert row.published_at==DATE and row.metadata['publication_conflict_resolved']
        assert len(row.metadata['publication_candidates'])==2
        assert {e['source_document'] for e in row.metadata['publication_evidence']}=={ROOT+'map.xml',ROOT+'news/a'}
    else:
        assert row.published_at is None and row.metadata['publication_conflict']
        if scenario=='denied':assert errors


@pytest.mark.asyncio
async def test_old_conflict_and_exhausted_slots_do_not_request():
    def fail(req): raise AssertionError('No request expected')
    async with HTTPClient(transport=httpx.MockTransport(fail)) as c:
        old=conflict(dates=(NOW-timedelta(days=2),NOW-timedelta(days=3)))
        rows,_=await resolve_publication_conflicts(c,AccessPolicy(ROOT,allowed=True),SiteProfile(site_url=ROOT),[old],checked_at=NOW,hours=24)
        assert rows==[old]
        c.article_request_budget=ArticleRequestBudget(0)
        row=conflict()
        rows,_=await resolve_publication_conflicts(c,AccessPolicy(ROOT,allowed=True),SiteProfile(site_url=ROOT),[row],checked_at=NOW,hours=24)
        assert rows==[row]


@pytest.mark.asyncio
async def test_leaf_article_is_not_learnable_listing():
    calls=[]
    async def handler(req):
        calls.append(str(req.url));return httpx.Response(200,text=article_html(),headers={'content-type':'text/html'})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'news/a'],AccessPolicy(ROOT,allowed=True),now=NOW,html_listing_urls={ROOT+'news/a'})
    assert calls==[ROOT+'news/a'] and d.observations[0].kind==SourceKind.ARTICLE
    assert d.articles[0].published_at==DATE


@pytest.mark.asyncio
async def test_report_contains_source_trace_and_resolved_evidence(tmp_path):
    body=news_xml().replace('</urlset>', f'<url><loc>{ROOT}news/a</loc><news:news><news:publication_date>{OTHER.isoformat()}</news:publication_date></news:news></url></urlset>')
    async def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(200,text=f'User-agent: *\nAllow: /\nSitemap: {ROOT}map.xml')
        if req.url.path=='/':return httpx.Response(200,text='<html></html>')
        if req.url.path=='/map.xml':return httpx.Response(200,text=body)
        if req.url.path=='/news/a':return httpx.Response(200,text=article_html())
        return httpx.Response(404)
    result=await NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite'),transport=httpx.MockTransport(handler)).scan(ROOT,now=NOW,no_learn=True)
    assert result.report.confirmed[0].metadata['publication_conflict_resolved']
    trace=next(o for o in result.report.source_trace if o['url']==ROOT+'map.xml')
    assert trace['parser_id']=='news_xml' and trace['dated']==2 and trace['recent']==1


@pytest.mark.asyncio
async def test_unresolved_window_conflict_cannot_claim_complete(tmp_path):
    body=news_xml().replace('</urlset>', f'<url><loc>{ROOT}news/a</loc><news:news><news:publication_date>{OTHER.isoformat()}</news:publication_date></news:news></url></urlset>')
    async def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(200,text=f'User-agent: *\nAllow: /\nSitemap: {ROOT}map.xml')
        if req.url.path=='/':return httpx.Response(200,text='<html></html>')
        if req.url.path=='/map.xml':return httpx.Response(200,text=body)
        if req.url.path=='/news/a':return httpx.Response(200,text=article_html(DATE-timedelta(minutes=2)))
        return httpx.Response(404)
    result=await NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite'),transport=httpx.MockTransport(handler)).scan(ROOT,now=NOW,no_learn=True)
    assert not result.report.confirmed and result.report.incomplete
    assert result.report.coverage_status=='unverified'
    assert 'publication_conflicts_unresolved' in result.reasons
