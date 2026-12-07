"""Controlled scheduling experiment, no publisher traffic."""
import asyncio
import time
from datetime import datetime,timezone

import httpx
import pytest
from fats_news.brain.models import SiteProfile,SourcePlan,PlanRole
from fats_news.core.client import HTTPClient
from fats_news.core.models import SourceKind
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources

ROOT="https://schedule.example/"
RSS=ROOT+"rss.xml"
ARCHIVE=ROOT+"archive-index.xml"
NOW=datetime(2026,12,6,17,tzinfo=timezone.utc)
LIMITS=dict(max_requests=12,max_total_bytes=8*1024*1024,max_source_documents=6,max_elapsed_seconds=2)

def feed(n,next_page=False):
    nav='<atom:link rel="next" href="/rss.xml?page=2"/>' if next_page else ""
    return '<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel>'+nav+f'<item><link>{ROOT}news/{n}</link><pubDate>Sun, 06 Dec 2026 16:30:00 GMT</pubDate></item></channel></rss>'

async def delayed_cohort(split=False, drift=False):
    profile=SiteProfile(ROOT,sources=(SourcePlan(RSS,SourceKind.RSS,"rss"),
        SourcePlan(ARCHIVE,SourceKind.SITEMAP_INDEX,"sitemap_index",role=PlanRole.INVENTORY)))
    calls=[]
    marks={}
    started=time.perf_counter()
    async def handler(req):
        calls.append(str(req.url))
        if str(req.url)==ARCHIVE:
            await asyncio.sleep(.12)
            marks["archive_return_ms"]=(time.perf_counter()-started)*1000
            return httpx.Response(200,text=feed(3,True) if drift else "<sitemapindex/>")
        if str(req.url)==RSS:
            return httpx.Response(200,text=feed(1,True))
        assert str(req.url)==RSS+"?page=2"
        marks["rss_next_start_ms"]=(time.perf_counter()-started)*1000
        await asyncio.sleep(.06)
        return httpx.Response(200,text=feed(2))
    async with HTTPClient(transport=httpx.MockTransport(handler),retries=0,**LIMITS) as client:
        out=await discover_sources(client,[RSS,ARCHIVE],AccessPolicy(ROOT,allowed=True),
            now=NOW,hours=24,follow_indexes=False,html_profile=profile,max_sources=6,workers=2,split_inventory=split)
        marks["total_ms"]=(time.perf_counter()-started)*1000
        return out,marks,calls

@pytest.mark.asyncio
async def test_measured_batch_barrier():
    out,marks,calls=await delayed_cohort()
    print("SCHEDULING_BASELINE",marks)
    assert marks["rss_next_start_ms"]>=marks["archive_return_ms"]
    assert {a.url for a in out.articles}=={ROOT+"news/1",ROOT+"news/2"}
    assert len(calls)==3


@pytest.mark.asyncio
async def test_experimental_lanes_unblock_live_pagination_without_more_requests():
    old,old_marks,old_calls=await delayed_cohort()
    new,new_marks,new_calls=await delayed_cohort(split=True)
    print("SCHEDULING_COMPARISON",{"baseline":old_marks,"split":new_marks})
    assert new.split_inventory_used
    assert new_marks["rss_next_start_ms"]<new_marks["archive_return_ms"]
    assert {(a.url,a.published_at) for a in old.articles}=={(a.url,a.published_at) for a in new.articles}
    assert sorted(old_calls)==sorted(new_calls)
    assert old.truncated==new.truncated
    assert len(new_calls)==3

@pytest.mark.asyncio
async def test_inventory_drift_is_incomplete_not_silently_covered():
    # The separated lane is experimental, not enabled by default.
    # A changed index is not proof that its newly advertised pages are old.
    new,_,_=await delayed_cohort(split=True,drift=True)
    assert new.split_inventory_used and new.truncated
    assert any("changed kind" in x for x in new.errors)


@pytest.mark.asyncio
@pytest.mark.parametrize("hard_documents,expected_children",[(16,4),(12,0)])
async def test_deep_learning_reserves_bounded_news_index_leaf_probes(tmp_path,monkeypatch,hard_documents,expected_children):
    # Synthetic reproduction of the observed BBC inventory shape, NOT
    # recorded BBC HTTP responses. The previous soft cap covered roots only.
    monkeypatch.setenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP","0")
    monkeypatch.setenv("FAST_NEWS_LIVE_SIBLING_RESERVE","0")
    indexes=[ROOT+"https-index-com-news.xml",ROOT+"https-index-com-mundo-news.xml"]
    ordinary=[ROOT+f"edition{i}/sitemap.xml" for i in range(10)]
    children={parent:[ROOT+f"https-sitemap-com-{edition}news-{i}.xml" for i in (1,2,3)]
              for parent,edition in zip(indexes,("","mundo-"))}
    children_flat={u for values in children.values() for u in values}
    calls=[]
    async def handler(req):
        u=str(req.url);calls.append(u)
        if u in indexes:
            return httpx.Response(200,text="<sitemapindex>"+ "".join(
                f"<sitemap><loc>{c}</loc></sitemap>" for c in children[u])+"</sitemapindex>")
        if u in ordinary:
            return httpx.Response(200,text="<urlset/>")
        assert u in children_flat
        n=u.rsplit("/",1)[-1].removesuffix(".xml")
        return httpx.Response(200,text='<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'
            f'<url><loc>{ROOT}news/{n}</loc><news:news><news:publication_date>2026-12-06T16:30:00Z</news:publication_date>'
            '<news:title>Fixture news</news:title></news:news></url></urlset>')
    async with HTTPClient(transport=httpx.MockTransport(handler),retries=0,
            max_requests=16,max_total_bytes=8*1024*1024,max_source_documents=hard_documents,max_elapsed_seconds=2) as client:
        out=await discover_sources(client,indexes+ordinary,AccessPolicy(ROOT,allowed=True),
            now=NOW,hours=24,follow_indexes=True,prefer_wordpress=True,
            preferred_root_urls=set(indexes),max_sources=12,workers=2,verify_structured_unknown=True)
        assert client.metrics.http_requests<=16
    assert set(indexes+ordinary)<=set(calls)
    assert len(children_flat.intersection(calls))==expected_children
    assert len(out.articles)==expected_children
    assert all(a.published_at==NOW.replace(hour=16,minute=30) for a in out.articles)
    assert out.truncated
    if expected_children:
        assert all(len(set(values)&set(calls))==2 for values in children.values())
        assert any("additional advertised news-index children" in x for x in out.errors)
