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
