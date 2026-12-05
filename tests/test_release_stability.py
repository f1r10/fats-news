import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient, HostCooldown, retry_after_seconds
from fats_news.discovery.homepage import discover_homepage, discover_robots
from fats_news.discovery.sources import discover_sources
from fats_news.brain.store import BrainStore
from fats_news.engine import NewsEngine

ROOT = "https://example.com/"
WWW = "https://www.example.com/"
NOW = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)


def test_retry_after_parsing():
    assert retry_after_seconds("120") == 120
    assert retry_after_seconds("invalid") == 60
    assert retry_after_seconds(None) == 60
    assert retry_after_seconds("Fri, 01 Jan 2100 00:00:00 GMT") > 60


@pytest.mark.asyncio
async def test_queued_requests_stop_on_429():
    requests = []
    async def handler(request):
        requests.append(str(request.url))
        return httpx.Response(429, headers={"Retry-After": "120"})
    async with HTTPClient(transport=httpx.MockTransport(handler), per_host_concurrency=1) as client:
        outcomes = await asyncio.gather(*(
            client.get(ROOT + str(i)) for i in range(8)
        ), return_exceptions=True)
        assert sum(getattr(x, "status_code", None) == 429 for x in outcomes) == 1
        assert sum(isinstance(x, HostCooldown) for x in outcomes) == 7
        assert client.rate_limited(WWW)
        assert client.metrics.http_requests == 1
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_retry_after_503_does_not_block_other_hosts():
    requests = []
    async def handler(request):
        requests.append(str(request.url))
        if request.url.host == "example.com":
            return httpx.Response(503, headers={"Retry-After": "120"})
        return httpx.Response(200)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        assert (await client.get(ROOT)).status_code == 503
        with pytest.raises(HostCooldown):
            await client.get(WWW + "news.xml")
        assert (await client.get("https://other.test/")).status_code == 200
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_canonical_navigation_hint():
    requests = []
    async def handler(request):
        url = str(request.url)
        requests.append(url)
        if url == ROOT + "robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:")
        if url == WWW + "robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\nSitemap: " + WWW + "news.xml")
        if url == ROOT:
            return httpx.Response(200, text='<html><a href="'+WWW+'">Home</a><a href="'+WWW+'a">A</a><a href="'+WWW+'b">B</a><a href="/latest-news">Latest news</a></html>')
        if url == WWW:
            return httpx.Response(200, text="<html></html>")
        return httpx.Response(404)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_homepage(client, ROOT)
    assert result.policy.root_url == WWW
    assert WWW + "news.xml" in result.candidate_urls
    assert requests.index(WWW + "robots.txt") < requests.index(WWW)


@pytest.mark.asyncio
async def test_canonical_explicit_source_hint():
    async def handler(request):
        url = str(request.url)
        if url == ROOT + "robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\nSitemap: " + WWW + "news.xml")
        if url == WWW + "robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\nSitemap: " + WWW + "news.xml")
        return httpx.Response(200, text="<html></html>")
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_homepage(client, ROOT)
    assert result.policy.root_url == WWW


@pytest.mark.asyncio
async def test_canonical_hint_does_not_bypass_robots():
    requests = []
    async def handler(request):
        url = str(request.url)
        requests.append(url)
        if url == ROOT + "robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:")
        if url == WWW + "robots.txt":
            return httpx.Response(403)
        if url == ROOT:
            return httpx.Response(200, text='<html><link rel="canonical" href="'+WWW+'"></html>')
        return httpx.Response(404)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_homepage(client, ROOT)
    assert result.policy.root_url == ROOT
    assert WWW not in requests


@pytest.mark.asyncio
async def test_trusted_robots_redirect_keeps_original_authority(monkeypatch):
    monkeypatch.setenv("FAST_NEWS_ROBOTS_REDIRECTS", '{"https://example.com/":"https://other.test/"}')
    async def handler(request):
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"Location": "https://other.test/robots.txt"})
        return httpx.Response(200, text="User-agent: *\nDisallow: /private\nSitemap: https://example.com/news.xml")
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        policy = await discover_robots(client, ROOT)
    assert policy.root_url == ROOT
    assert policy.permits(ROOT + "news.xml")
    assert not policy.permits(ROOT + "private")
    assert not policy.permits("https://other.test/news.xml")


@pytest.mark.asyncio
async def test_rate_limited_scan_keeps_brain(tmp_path):
    from fats_news.brain.models import SiteProfile
    brain = BrainStore(tmp_path / "brain.sqlite3")
    profile = brain.save(SiteProfile(site_url=ROOT), now=NOW)
    requests = []
    async def handler(request):
        requests.append(str(request.url))
        return httpx.Response(429, headers={"Retry-After": "120"})
    result = await NewsEngine(brain=brain, transport=httpx.MockTransport(handler)).scan(ROOT, now=NOW)
    assert len(requests) == 1
    assert not result.brain_saved
    assert brain.load(ROOT).revision == profile.revision
    assert "host_rate_limited" in result.reasons
