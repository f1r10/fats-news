"""Final round regressions derived from live benchmark failure shapes.
All publisher traffic is replaced with deterministic HTTPX MockTransport.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fats_news.brain.compiler import compile_strategy
from fats_news.brain.models import SiteProfile, URLPattern
from fats_news.brain.planner import create_execution_plan
from fats_news.brain.store import BrainStore, encode_profile
from fats_news.core.client import HTTPClient
from fats_news.core.coverage_budget import archive_partition, live_sitemap_family
from fats_news.core.models import Article, ScanMode, SourceKind
from fats_news.discovery.articles import ArticleRequestBudget, extract_articles, resolve_publication_conflicts
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import SourceDiscovery, SourceObservation, discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.merge import merge_articles

ROOT = 'https://final.example/'
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
DATE = NOW - timedelta(hours=2)


def sitemap(urls):
    return '<sitemapindex>' + ''.join(f'<sitemap><loc>{ROOT}{u}</loc></sitemap>' for u in urls) + '</sitemapindex>'


def newsmap(items):
    return '<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">' + ''.join(
        f'<url><loc>{ROOT}{path}</loc><news:news><news:publication_date>{date.isoformat()}</news:publication_date></news:news></url>'
        for path, date in items) + '</urlset>'


def article_page(date=DATE):
    return f'<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="{date.isoformat()}"></head><body><h1>Article headline here</h1></body></html>'


def listing(paths):
    return '<html><body>' + ''.join(f'<article><h2><a href="/{path}">A news article headline {path}</a></h2></article>' for path in paths) + '</body></html>'


def test_embedded_year_in_section_name_not_archive():
    u = ROOT + 'sitemaps/agenda2030_sitemap_new.xml'
    assert archive_partition(u) is None
    assert live_sitemap_family(u) == live_sitemap_family(ROOT+'sitemaps/business_sitemap_new.xml')
    assert live_sitemap_family(ROOT+'sitemaps/2021-12_sitemap_new.xml') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('reserve,hard,expected',[(12,150,63),(0,150,59),(12,60,59)])
async def test_live_section_family_reserve_is_bounded(monkeypatch,reserve,hard,expected):
    monkeypatch.setenv('FAST_NEWS_LIVE_SIBLING_RESERVE',str(reserve))
    children = [f'sitemaps/section{i:02d}_sitemap_new.xml' for i in range(62)] + ['sitemaps/agenda2030_sitemap_new.xml']
    async def handler(req):
        path=req.url.path.lstrip('/')
        if path=='index.xml':
            return httpx.Response(200,text=sitemap(children))
        assert path in children
        return httpx.Response(200,text=newsmap([(f'news/{children.index(path)}',DATE)]))
    async with HTTPClient(transport=httpx.MockTransport(handler),max_source_documents=hard) as c:
        d=await discover_sources(c,[ROOT+'index.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,max_sources=60,prefer_wordpress=True)
        assert c.source_documents <= hard
    assert len({a.url for a in d.articles}) == expected
    assert d.truncated == (expected != 63)


@pytest.mark.asyncio
async def test_live_family_reserve_does_not_expand_unrelated_archive(monkeypatch):
    children=[f'old-{i}.xml' for i in range(20)]
    async def handler(req):
        return httpx.Response(200,text=sitemap(children) if req.url.path=='/index.xml' else '<urlset/>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        d=await discover_sources(c,[ROOT+'index.xml'],AccessPolicy(ROOT,allowed=True),now=NOW,max_sources=12,prefer_wordpress=True)
    assert len(d.executed_urls)==12 and d.truncated


@pytest.mark.asyncio
async def test_cohort_is_deterministic_and_redistributes_short_source(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_MAX_ARTICLE_REQUESTS','6')
    sets={'list-a':['news/shared','news/a1','news/a2','news/a3','news/a4'],
          'list-b':['news/shared','news/b1','news/b2','news/b3','news/b4'],
          'list-c':['news/c1']}
    async def execute(reverse):
        calls=[]
        async def handler(req):
            path=req.url.path.lstrip('/')
            if path in sets:
                if (path=='list-a')==reverse:
                    await asyncio.sleep(.001)
                return httpx.Response(200,text=listing(sets[path]),headers={'content-type':'text/html'})
            calls.append(path)
            return httpx.Response(200,text=article_page())
        urls=[ROOT+x for x in sets]
        if reverse:
            urls.reverse()
        profile=SiteProfile(site_url=ROOT,url_patterns=(URLPattern(('=news',':slug'),support=100),)) if reverse else None
        async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
            d=await discover_sources(c,urls,AccessPolicy(ROOT,allowed=True),now=NOW,html_profile=profile,html_listing_urls=set(urls))
            assert c.article_request_budget.remaining==0
        assert len(calls)==len(set(calls))==6
        assert 'news/c1' in calls and 'news/shared' in calls
        assert any(p.startswith('news/a') for p in calls) and any(p.startswith('news/b') for p in calls)
        assert ROOT+'news/shared' in {a.url for a in d.source_articles[ROOT+'list-a']}
        assert ROOT+'news/shared' in {a.url for a in d.source_articles[ROOT+'list-b']}
        return set(calls),{a.url for a in d.articles}
    assert await execute(False)==await execute(True)


def test_compiler_retains_date_corroborating_fallback_without_article_history(tmp_path):
    u=ROOT+'news/article-unique-id'
    a,b=ROOT+'fast.xml',ROOT+'slow.xml'
    d=SourceDiscovery(observations=[SourceObservation(url=a,success=True,kind=SourceKind.RSS,parser_id='rss',parser_version=1,duration_ms=10),
        SourceObservation(url=b,success=True,kind=SourceKind.RSS,parser_id='rss',parser_version=1,duration_ms=100)],
        source_articles={a:[Article(url=u,published_at=DATE)],b:[Article(url=u,published_at=DATE-timedelta(minutes=1))]})
    profile=compile_strategy(ROOT,d,checked_at=NOW)
    assert len(profile.primary_sources)==1 and len(profile.fallback_sources)==1
    assert 'publication:corroboration' in profile.fallback_sources[0].coverage_groups
    assert u not in encode_profile(profile)
    db=BrainStore(tmp_path/'brain.sqlite3'); db.save(profile,now=NOW)
    loaded=db.load(ROOT)
    assert loaded.last_learned_at==NOW
    assert set(create_execution_plan(loaded,now=NOW).initial_urls)=={a,b}


@pytest.mark.asyncio
async def test_resolver_reuses_exact_article_evidence_even_when_budget_empty():
    u=ROOT+'news/a'; calls=[]
    async def handler(req):
        calls.append(str(req.url));return httpx.Response(200,text=article_page())
    policy=AccessPolicy(ROOT,allowed=True);profile=SiteProfile(site_url=ROOT)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as c:
        c.article_request_budget=ArticleRequestBudget(1)
        await extract_articles(c,policy,profile,[u],max_candidates=1,request_budget=c.article_request_budget)
        conflicts=merge_articles([Article(url=u,published_at=DATE),Article(url=u,published_at=DATE-timedelta(minutes=1))])
        rows,errors=await resolve_publication_conflicts(c,policy,profile,conflicts,checked_at=NOW,hours=24)
        assert c.article_request_budget.remaining==0
    assert calls==[u] and not errors and rows[0].published_at==DATE
    assert rows[0].metadata['publication_conflict_resolved']


@pytest.mark.asyncio
async def test_rolling_inventory_follows_new_chunk_without_full_archive(tmp_path):
    current=[1]
    calls=[]
    async def handler(req):
        path=req.url.path.lstrip('/');calls.append(path)
        if path=='robots.txt':
            return httpx.Response(200,text='User-agent: *\nDisallow:\n'+''.join(f'Sitemap: {ROOT}{p}\n' for p in ['sitemap/today','archive-a.xml','archive-b.xml']))
        if path=='': return httpx.Response(200,text='<html>News site</html>')
        if path=='sitemap/today': return httpx.Response(200,text=sitemap([f'news-today-{i}.xml' for i in current]))
        if path in ['archive-a.xml','archive-b.xml']: return httpx.Response(200,text=sitemap([path+'-old.xml']))
        if path.endswith('-old.xml'): return httpx.Response(200,text='<urlset/>')
        if path.startswith('news-today-'):
            return httpx.Response(200,text=newsmap([(f'news/live-{path[-5]}',DATE)]))
        return httpx.Response(404)
    def engine():return NewsEngine(brain=BrainStore(tmp_path/'rolling.sqlite3'),transport=httpx.MockTransport(handler))
    first=await engine().scan(ROOT,now=NOW)
    assert first.brain_saved and len(first.report.confirmed)==1
    current.append(2);calls.clear()
    second=await engine().scan(ROOT,now=NOW)
    assert second.report.mode==ScanMode.FAST,second.reasons
    assert {a.url for a in second.report.confirmed}=={ROOT+'news/live-1',ROOT+'news/live-2'}
    assert 'rolling_inventory_expanded' in second.reasons
    assert 'archive-a.xml' not in calls and 'archive-b.xml' not in calls
    assert second.brain_saved and ROOT+'news-today-2.xml' in {s.url for s in second.profile.sources}


@pytest.mark.asyncio
@pytest.mark.parametrize('days,hours',[(30,24),(120,24),(30,48),(120,48),(120,72)])
async def test_restart_long_idle_fresh_dates_and_changed_windows(tmp_path,days,hours):
    state={'now':NOW,'generation':1}
    async def handler(req):
        path=req.url.path.lstrip('/')
        if path=='robots.txt':return httpx.Response(200,text=f'User-agent: *\nDisallow:\nSitemap: {ROOT}news.xml\n')
        if path=='':return httpx.Response(200,text='<html>News</html>')
        if path=='news.xml':
            return httpx.Response(200,text=newsmap([(f'news/{state["generation"]}-{age}',state['now']-timedelta(hours=age)) for age in (2,20,36,60,96)]))
        return httpx.Response(404)
    def engine():return NewsEngine(brain=BrainStore(tmp_path/'idle.sqlite3'),transport=httpx.MockTransport(handler))
    cold=await engine().scan(ROOT,now=NOW)
    assert cold.brain_saved
    state['now']+=timedelta(days=days);state['generation']=2
    second=await engine().scan(ROOT,hours=hours,now=state['now'],no_learn=True)
    expected={ROOT+f'news/2-{age}' for age in (2,20,36,60,96) if age<=hours}
    assert {a.url for a in second.report.confirmed}==expected
    assert 'idle_strategy_revalidation' in second.reasons
    assert second.report.mode==ScanMode.FAST
    assert second.report.coverage_status=='unverified'
    profile=engine().brain.load(ROOT)
    assert profile.last_learned_at==NOW
    assert ROOT+'news/1-2' not in encode_profile(profile)


def load_acceptance():
    import importlib.util
    from pathlib import Path
    path=Path(__file__).resolve().parents[1]/'tools'/'acceptance_live.py'
    spec=importlib.util.spec_from_file_location('round6_acceptance',path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize('bad,reason',[
    ('reference_limit','REFERENCE:resource_limit'),
    ('recovery','not_measurable_fast'),
    ('date_conflict','cross_phase_publication_conflict'),
    ('missing','observed_union_recall_below_99_or_unknown'),
    ('unknown_date','unresolved_publication_evidence'),
])
def test_acceptance_gate_remains_strict(bad,reason):
    mod=load_acceptance()
    row={'phases':{p:{'status':'complete','mode':p,'incomplete':False} for p in ['COLD','FAST','REFERENCE']},
         'speedup':6.0,'observed_union':{'recall':1.0,'date_conflicts':0},'reference_fast':{'reference':100,'recall':1.0,'date_conflicts':0}}
    assert mod.assess_gate(row)['observed_gate_passed']
    if bad=='reference_limit':row['phases']['REFERENCE'].update(status='resource_limit',incomplete=True)
    if bad=='recovery':row['phases']['FAST']['mode']='RECOVERY'
    if bad=='date_conflict':row['reference_fast']['date_conflicts']=1
    if bad=='missing':row['observed_union']['recall']=.98
    if bad=='unknown_date':row['phases']['FAST']['publication_conflicts']=[{'url':ROOT+'news/a'}]
    assert not mod.assess_gate(row)['observed_gate_passed'] and reason in row['gate_failures']


def test_acceptance_atomic_report(tmp_path):
    mod=load_acceptance(); path=tmp_path/'report.json'
    mod.write_report(path,{'state':'valid'})
    with pytest.raises(ValueError):mod.write_report(path,{'invalid':float('nan')})
    assert json.loads(path.read_text())=={'state':'valid'}
    assert list(tmp_path.iterdir())==[path]
