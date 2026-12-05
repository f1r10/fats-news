from datetime import datetime, timezone, timedelta

import httpcore
import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient
from fats_news.core.models import Article, DateStatus
from fats_news.core.public_transport import PublicNetworkBackend, PublicHTTPTransport, public_ip
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles

ROOT = "https://example.com/"
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.0.1", "::1", "fe80::1", "::ffff:8.8.8.8", "224.0.0.1", "ff02::1", "0.0.0.0"])
def test_non_public_or_ambiguous_ip(ip):
    assert not public_ip(ip)


@pytest.mark.asyncio
async def test_dns_rebinding_boundary_pins_numeric_ip():
    connected = []
    async def resolver(host, port):
        assert host == "example.com"
        return ("93.184.216.34",)
    class Backend:
        async def connect_tcp(self, host, port, **kwargs):
            connected.append((host, port))
            return object()
    backend = PublicNetworkBackend(resolver=resolver, backend=Backend())
    await backend.connect_tcp("example.com", 443, timeout=1)
    assert connected == [("93.184.216.34", 443)]


@pytest.mark.asyncio
async def test_dns_mixed_public_private_is_rejected_before_connect():
    async def resolver(host, port):
        return ("93.184.216.34", "169.254.169.254")
    class Backend:
        async def connect_tcp(self, *args, **kwargs):
            pytest.fail("must not connect to any address")
    backend = PublicNetworkBackend(resolver=resolver, backend=Backend())
    with pytest.raises(httpcore.ConnectError, match="non-public"):
        await backend.connect_tcp("example.com", 443, timeout=1)


@pytest.mark.asyncio
async def test_transport_preserves_http_host_and_maps_connection_failure():
    # httpcore's in-memory backend needs no external network.
    backend = httpcore.AsyncMockBackend([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])
    async with httpx.AsyncClient(transport=PublicHTTPTransport(backend=backend), trust_env=False) as client:
        response = await client.get(ROOT)
        assert response.text == "ok"
        assert response.url.host == "example.com"
    async def resolver(host, port):
        return ("127.0.0.1",)
    async with httpx.AsyncClient(transport=PublicHTTPTransport(backend=PublicNetworkBackend(resolver=resolver)), trust_env=False) as client:
        with pytest.raises(httpx.ConnectError, match="non-public"):
            await client.get(ROOT)


def test_conflict_cannot_be_erased_by_merging_again():
    a = Article(ROOT+"a", published_at=NOW)
    b = Article(ROOT+"a", published_at=NOW-timedelta(hours=1))
    first = merge_articles([a,b])[0]
    second = merge_articles([first,a])[0]
    assert second.published_at is None
    assert second.metadata["publication_conflict"]
    assert len(second.metadata["publication_candidates"]) == 2
    assert classify_articles([second], now=NOW, hours=24)[0].date_status == DateStatus.UNKNOWN_DATE


def listing(ids, next_link=None):
    cards = ''.join(f'<article><h2><a href="/news/{i}">An article with title {i}</a></h2><time datetime="2026-12-05T10:00:00Z">10:00</time></article>' for i in ids)
    nav = f'<a rel="next" href="{next_link}">Next</a>' if next_link else ''
    return f'<html><body>{cards}{nav}</body></html>'


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_html_pagination_collects_pages_without_article_requests(loop):
    seen=[]
    async def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, text=listing([1,2], "/list2") if request.url.path == "/list1" else listing([3,4], "/list1" if loop else None), headers={"content-type":"text/html"})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [ROOT+"list1"], AccessPolicy(ROOT, allowed=True), now=NOW, max_sources=1, html_listing_urls={ROOT+"list1"})
        assert client.source_documents == 2
    assert seen == ["/list1", "/list2"]
    assert {a.url for a in result.articles} == {ROOT+f"news/{i}" for i in range(1,5)}
    assert result.pagination_incomplete is loop
    assert result.truncated is loop


@pytest.mark.asyncio
async def test_html_pagination_never_fetches_external_next():
    seen=[]
    async def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, text=listing([1,2], "https://unrelated.example/page2"), headers={"content-type":"text/html"})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [ROOT+"list1"], AccessPolicy(ROOT, allowed=True), now=NOW, max_sources=1, html_listing_urls={ROOT+"list1"})
    assert seen == [ROOT+"list1"]
    assert result.pagination_incomplete and result.truncated
    assert len(result.articles)==2


@pytest.mark.asyncio
async def test_wp_page_two_does_not_admit_external_articles():
    async def handler(request):
        second = request.url.params.get("page") == "2"
        items = [{"id":1, "date_gmt":"2026-12-05T10:00:00", "link":ROOT+"a"}] if not second else [
            {"id":2,"date_gmt":"2026-12-05T09:00:00","link":"https://other.example/b"},
            {"id":3,"date_gmt":"2026-12-05T08:00:00","link":ROOT+"c"}]
        return httpx.Response(200, json=items, headers={"X-WP-TotalPages":"2"})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client,[ROOT+"wp-json/wp/v2/posts"],AccessPolicy(ROOT,allowed=True),now=NOW)
    assert {a.url for a in result.articles}=={ROOT+"a",ROOT+"c"}
    assert result.pagination_incomplete


@pytest.mark.asyncio
async def test_soft_source_limit_can_learn_useful_provisional_root(tmp_path):
    feed = '<rss version="2.0"><channel><title>News</title><item><link>'+ROOT+'news/1</link><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>'
    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /\nSitemap: "+ROOT+"news.xml\nSitemap: "+ROOT+"archive.xml")
        if request.url.path == "/news.xml":
            return httpx.Response(200,text=feed)
        if request.url.path == "/":
            return httpx.Response(200,text="<html></html>")
        return httpx.Response(200,text="<urlset/>")
    brain=BrainStore(tmp_path/"brain.sqlite3")
    engine=NewsEngine(brain=brain,transport=httpx.MockTransport(handler),max_sources=1)
    first=await engine.scan(ROOT,now=NOW)
    assert first.report.status=="source_limit"
    assert first.report.incomplete and first.report.coverage_status=="unverified"
    assert first.brain_saved and brain.load(ROOT).primary_sources
    assert first.profile.coverage_estimate is None
    assert "provisional_strategy_learned" in first.reasons
    warm=await engine.scan(ROOT,now=NOW,no_learn=True)
    assert len(warm.report.confirmed)==1
    assert warm.report.coverage_status=="unverified"


@pytest.mark.asyncio
async def test_nested_gzip_cannot_exceed_shared_decoded_budget():
    import gzip
    body = gzip.compress(b"<urlset>" + b" "*10000 + b"</urlset>")
    async def handler(request):
        return httpx.Response(200, content=body)
    async with HTTPClient(transport=httpx.MockTransport(handler), max_total_bytes=1000) as client:
        result = await discover_sources(client, [ROOT+"map.xml.gz"], AccessPolicy(ROOT, allowed=True), now=NOW)
        assert client.resource_limited and result.truncated
        assert not result.observations[0].success
        # Decompress no more than remaining budget plus one byte.
        assert client.metrics.downloaded_bytes == 1001



@pytest.mark.asyncio
async def test_html_single_denial_prevents_learning(tmp_path):
    async def handler(request):
        path=request.url.path
        if path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if path=="/":
            return httpx.Response(200,text='<html><article><h2><a href="/news/1">News one title</a></h2></article><article><h2><a href="/news/2">News two title</a></h2></article></html>',headers={"content-type":"text/html"})
        if path=="/news/1":
            return httpx.Response(403)
        if path=="/news/2":
            return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-05T10:00:00Z"></head><body><h1>News article</h1></body></html>')
        return httpx.Response(404)
    result=await NewsEngine(brain=BrainStore(tmp_path/"brain.sqlite3"),transport=httpx.MockTransport(handler)).scan(ROOT,now=NOW)
    assert result.report.status=="access_denied"
    assert not result.brain_saved
    assert [a.url for a in result.report.confirmed]==[ROOT+"news/2"]
