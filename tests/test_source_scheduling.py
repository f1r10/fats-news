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

async def delayed_cohort():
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
            return httpx.Response(200,text="<sitemapindex/>")
        if str(req.url)==RSS:
            return httpx.Response(200,text=feed(1,True))
        assert str(req.url)==RSS+"?page=2"
        marks["rss_next_start_ms"]=(time.perf_counter()-started)*1000
        await asyncio.sleep(.06)
        return httpx.Response(200,text=feed(2))
    async with HTTPClient(transport=httpx.MockTransport(handler),retries=0,**LIMITS) as client:
        out=await discover_sources(client,[RSS,ARCHIVE],AccessPolicy(ROOT,allowed=True),
            now=NOW,hours=24,follow_indexes=False,html_profile=profile,max_sources=6,workers=2)
        marks["total_ms"]=(time.perf_counter()-started)*1000
        return out,marks,calls

@pytest.mark.asyncio
async def test_measured_batch_barrier():
    out,marks,calls=await delayed_cohort()
    print("SCHEDULING_BASELINE",marks)
    assert marks["rss_next_start_ms"]>=marks["archive_return_ms"]
    assert {a.url for a in out.articles}=={ROOT+"news/1",ROOT+"news/2"}
    assert len(calls)==3
