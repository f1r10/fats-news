from datetime import datetime,timezone,timedelta
from pathlib import Path
import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.discovery.homepage import discover_robots
from fats_news.discovery.sources import discover_sources
from fats_news.discovery.source_snapshot import SourceSnapshotCache
from fats_news.parsers.dates import classify_articles

ROOT="https://snapshot.example/"
FEED=ROOT+"rss.xml"
NOW=datetime(2026,12,6,17,tzinfo=timezone.utc)

def body(now):
    stamp=(now-timedelta(minutes=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return f"<rss><channel><item><link>{ROOT}news/1</link><pubDate>{stamp}</pubDate></item></channel></rss>"

async def scan(path,now,handler):
    async with HTTPClient(transport=httpx.MockTransport(handler),retries=0) as client:
        client.source_snapshot_cache=SourceSnapshotCache(path)
        policy=await discover_robots(client,ROOT,exact_origin=True)
        out=await discover_sources(client,[FEED],policy,hours=1,now=now,follow_indexes=False)
        return out,client.metrics,client.source_snapshot_cache

@pytest.mark.asyncio
@pytest.mark.parametrize("validator",["etag","last-modified"])
async def test_revalidation_and_current_window(tmp_path,validator):
    path=tmp_path/"snapshots.sqlite3"
    value='"v1"' if validator=="etag" else "Sun, 06 Dec 2026 17:00:00 GMT"
    request_header="if-none-match" if validator=="etag" else "if-modified-since"
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.headers.get(request_header)==value:
            return httpx.Response(304,headers={validator:value})
        return httpx.Response(200,text=body(NOW),headers={validator:value})
    before,m1,_=await scan(path,NOW,handler)
    after,m2,cache=await scan(path,NOW+timedelta(minutes=40),handler)
    assert before.observations[0].success and after.observations[0].success
    assert cache.hits==1 and after.observations[0].http_status==304
    assert m1.http_requests==m2.http_requests==2
    assert m2.downloaded_bytes<m1.downloaded_bytes
    assert m2.parsed_documents==0
    assert classify_articles(after.articles,hours=1,now=NOW+timedelta(minutes=40))[0].date_status.value=="OUT_OF_RANGE"

@pytest.mark.asyncio
@pytest.mark.parametrize('blocked_status',[403,429])
async def test_changed_etag_and_access_restriction_never_hide_failure(tmp_path,blocked_status):
    path=tmp_path/"snapshots.sqlite3"
    phase=1
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if phase==1:
            return httpx.Response(200,text=body(NOW),headers={"etag":'"v1"'})
        assert req.headers["if-none-match"]==('"v1"' if phase==2 else '"v2"')
        if phase==2:
            return httpx.Response(200,text=body(NOW+timedelta(minutes=20)),headers={"etag":'"v2"'})
        return httpx.Response(blocked_status,headers={"Retry-After":"120"})
    await scan(path,NOW,handler)
    phase=2
    got,_,cache=await scan(path,NOW+timedelta(minutes=20),handler)
    assert cache.hits==0 and got.articles[0].published_at==NOW-timedelta(minutes=10)
    phase=3
    got,_,cache=await scan(path,NOW+timedelta(minutes=30),handler)
    assert cache.hits==0 and not got.articles and not got.observations[0].success

@pytest.mark.asyncio
async def test_missing_snapshot_304_is_failure(tmp_path):
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        assert "if-none-match" not in req.headers
        return httpx.Response(304)
    got,_,cache=await scan(tmp_path/"missing.sqlite3",NOW,handler)
    assert not got.observations[0].success and "without compatible" in got.observations[0].error
    assert not got.articles and cache.hits==0

@pytest.mark.asyncio
async def test_policy_change_invalidates_scope(tmp_path):
    path=tmp_path/"snapshots.sqlite3"
    changed=False
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /\n"+("Disallow: /private\n" if changed else ""))
        assert "if-none-match" not in req.headers
        return httpx.Response(200,text=body(NOW),headers={"etag":'"v1"'})
    await scan(path,NOW,handler)
    changed=True
    _,_,cache=await scan(path,NOW+timedelta(minutes=1),handler)
    assert cache.hits==0

@pytest.mark.asyncio
@pytest.mark.parametrize("change",["timezone","parser"])
async def test_publication_or_parser_change_invalidates_scope(tmp_path,monkeypatch,change):
    from fats_news.discovery import source_snapshot
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\\nAllow: /")
        assert "if-none-match" not in req.headers
        return httpx.Response(200,text=body(NOW),headers={"etag":'"v1"'})
    path=tmp_path/"snapshots.sqlite3"
    await scan(path,NOW,handler)
    if change=="timezone":
        monkeypatch.setenv("FAST_NEWS_SITE_TIMEZONES",'{"snapshot.example":"Asia/Baku"}')
    else:
        monkeypatch.setattr(source_snapshot,"parser_fingerprint",lambda:"new-version")
    _,_,cache=await scan(path,NOW+timedelta(minutes=1),handler)
    assert cache.hits==0

@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["atom","index"])
async def test_other_structured_snapshots(tmp_path,kind):
    xml=(f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>{ROOT}news/1</id><link href="{ROOT}news/1"/><published>{NOW.isoformat()}</published><title>News</title></entry></feed>' if kind=="atom" else f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>{ROOT}news.xml</loc><lastmod>{NOW.isoformat()}</lastmod></sitemap></sitemapindex>')
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\\nAllow: /")
        if req.headers.get("if-none-match")=='"v1"':
            return httpx.Response(304,headers={"etag":'"v1"'})
        return httpx.Response(200,text=xml,headers={"etag":'"v1"'})
    path=tmp_path/"snapshots.sqlite3"
    old,m1,_=await scan(path,NOW,handler)
    new,m2,cache=await scan(path,NOW,handler)
    assert cache.hits==1 and m2.downloaded_bytes<m1.downloaded_bytes
    assert [(a.url,a.published_at) for a in old.articles]==[(a.url,a.published_at) for a in new.articles]
    assert len(new.articles)==(1 if kind=="atom" else 0)
    assert old.edges==new.edges
