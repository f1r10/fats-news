from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient, ScanResourceLimit
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.dates import parse_publication_date


@pytest.mark.asyncio
async def test_request_budget_is_atomic_across_concurrent_requests():
    calls = []

    async def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, text="ok")

    async with HTTPClient(transport=httpx.MockTransport(handler), max_requests=2) as client:
        results = await __import__("asyncio").gather(
            *(client.get(f"https://example.com/{i}") for i in range(8)),
            return_exceptions=True,
        )
        assert len(calls) == 2
        assert client.metrics.http_requests == 2
        assert sum(isinstance(item, ScanResourceLimit) for item in results) == 6


@pytest.mark.asyncio
async def test_scan_budget_preserves_partial_results(tmp_path):
    rss = b'''<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>News</title><atom:link rel="next" href="https://example.com/feed2.xml"/><item><link>https://example.com/a</link><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>'''
    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\nSitemap: https://example.com/feed.xml")
        if request.url.path == "/feed.xml":
            return httpx.Response(200, content=rss)
        return httpx.Response(200, text="<html></html>")

    engine = NewsEngine(brain=BrainStore(tmp_path / "brain.sqlite3"),
                        transport=httpx.MockTransport(handler), max_requests=3)
    result = await engine.scan("https://example.com", now=datetime(2026, 12, 5, 12, tzinfo=timezone.utc))
    assert result.report.metrics.http_requests == 3
    assert result.report.incomplete
    assert result.report.status == "resource_limit"
    assert not result.brain_saved


@pytest.mark.asyncio
async def test_atom_pagination_loop_and_article_scope():
    documents = {
        "/feed": b'''<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="/page2"/><entry><link href="https://example.com/a"/><published>2026-12-05T10:00:00Z</published></entry><entry><link href="https://other.example/b"/><published>2026-12-05T10:00:00Z</published></entry></feed>''',
        "/page2": b'''<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="/feed"/><entry><link href="https://example.com/c"/><published>2026-12-05T09:00:00Z</published></entry></feed>''',
    }
    async def handler(request):
        return httpx.Response(200, content=documents[request.url.path])

    policy = AccessPolicy(root_url="https://example.com/", allowed=True)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, ["https://example.com/feed"], policy,
                                        now=datetime(2026, 12, 5, 12, tzinfo=timezone.utc))
        assert client.metrics.http_requests == 2
    assert {article.url for article in result.articles} == {
        "https://example.com/a", "https://example.com/c"}
    assert result.truncated
    assert any("pagination loop" in error for error in result.errors)


@pytest.mark.asyncio
async def test_source_document_budget_is_shared_across_discovery_calls():
    feed = b'''<rss version="2.0"><channel><title>News</title></channel></rss>'''
    calls = []
    async def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=feed)

    policy = AccessPolicy(root_url="https://example.com/", allowed=True)
    async with HTTPClient(transport=httpx.MockTransport(handler),
                          max_source_documents=1) as client:
        first = await discover_sources(client, ["https://example.com/feed1"], policy)
        second = await discover_sources(client, ["https://example.com/feed2"], policy)
        assert first.observations[0].success
        assert second.truncated
        assert client.resource_limited
    assert calls == ["https://example.com/feed1"]


@pytest.mark.asyncio
async def test_decoded_byte_budget_stops_response():
    async def handler(request):
        return httpx.Response(200, content=b"123456")
    async with HTTPClient(transport=httpx.MockTransport(handler), max_total_bytes=5) as client:
        with pytest.raises(ScanResourceLimit):
            await client.get("https://example.com/feed")
        assert client.resource_limited
        assert client.metrics.downloaded_bytes == 6


def test_ambiguous_and_nonexistent_local_publication_times_remain_unknown():
    zone = ZoneInfo("America/New_York")
    assert parse_publication_date("2026-11-01T01:30:00", default_timezone=zone) is None
    assert parse_publication_date("2026-03-08T02:30:00", default_timezone=zone) is None
    assert parse_publication_date("2026-11-01T01:30:00-04:00") == datetime(
        2026, 11, 1, 5, 30, tzinfo=timezone.utc)
