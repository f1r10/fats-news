import asyncio
from datetime import datetime, timezone
import httpx
import pytest
from fats_news.core.client import HTTPClient, AccessChallenge
from fats_news.core.coverage_budget import adaptive_cap, source_hints
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources

ROOT = "https://example.com/"
NOW = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)


def test_cap_is_opt_in(monkeypatch):
    monkeypatch.delenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP", raising=False)
    assert adaptive_cap(12, enabled=True) == 12
    monkeypatch.setenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP", "60")
    assert adaptive_cap(12, enabled=True) == 60
    assert adaptive_cap(12, enabled=False) == 12
    assert adaptive_cap(3, enabled=True) == 3


def test_priorities_distinguish_real_source_from_article():
    def hints(path, root=False):
        return source_hints(ROOT + path, root=root, now=NOW, hours=24)
    assert hints("en/news-sitemap.xml")[0] > hints("culture/article/a-news-story")[0]
    assert hints("de/sitemap.xml", True)[1]
    assert not hints("author-sitemap.xml", True)[1]
    assert not hints("post-sitemap-202401.xml", True)[1]
    assert hints("post-sitemap-202612.xml")[1]


@pytest.mark.asyncio
async def test_challenge_never_parsed_or_retried():
    requests = []
    async def handler(request):
        requests.append(str(request.url))
        return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="<html>Challenge</html>")
    async with HTTPClient(transport=httpx.MockTransport(handler), per_host_concurrency=1) as client:
        results = await asyncio.gather(*(client.get(ROOT+str(i)) for i in range(8)), return_exceptions=True)
        assert all(isinstance(x, AccessChallenge) for x in results)
        assert client.challenge_blocked(ROOT)
        assert not client.rate_limited(ROOT)
        assert client.metrics.http_requests == 1
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_adaptive_cold_discovers_beyond_soft_limit(monkeypatch):
    monkeypatch.setenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP", "18")
    urls = [ROOT+f"edition-{i}/news.xml" for i in range(15)]
    async def handler(request):
        i = request.url.path.split("/")[1]
        return httpx.Response(200, text=f"""<rss version='2.0'><channel><title>News</title><link>{ROOT}</link><description>News</description><item><title>Article {i}</title><link>{ROOT}article/{i}</link><pubDate>Fri, 04 Dec 2026 19:00:00 GMT</pubDate></item></channel></rss>""")
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, urls, AccessPolicy(root_url=ROOT, allowed=True), now=NOW, hours=24, max_sources=12, prefer_wordpress=True)
    assert len(result.executed_urls) == 15
    assert len(result.articles) == 15


@pytest.mark.asyncio
async def test_reference_keeps_explicit_budget(monkeypatch):
    monkeypatch.setenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP", "18")
    urls = [ROOT+f"edition-{i}/news.xml" for i in range(15)]
    async def handler(request):
        return httpx.Response(404)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, urls, AccessPolicy(root_url=ROOT, allowed=True), now=NOW, hours=24, max_sources=12, prefer_wordpress=False)
    assert len(result.executed_urls) == 12
    assert result.truncated


def test_sample_family_keeps_category_and_edition_separate():
    from fats_news.discovery.sources import sitemap_sample_family
    a = ROOT + 'sitemap.xml?categoryid=25&pageIndex=1&pageSize=100'
    b = ROOT + 'sitemap.xml?pageSize=100&pageIndex=2&categoryid=25'
    c = ROOT + 'sitemap.xml?categoryid=27&pageIndex=1&pageSize=100'
    assert sitemap_sample_family(a) == sitemap_sample_family(b)
    assert sitemap_sample_family(a) != sitemap_sample_family(c)
    assert sitemap_sample_family(ROOT+'sitemap_1015.xml') == sitemap_sample_family(ROOT+'sitemap_590.xml')
    assert sitemap_sample_family(ROOT+'sitemap-2026-12.xml') is None
    assert sitemap_sample_family(ROOT+'latest?page=1') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('optimized', [True, False])
async def test_large_undated_sitemap_family_bounded_only_in_optimized_scan(optimized):
    index = ROOT + 'sitemap.xml'
    children = [index + '?page=' + str(i) for i in range(1, 21)]
    feed = ROOT + 'feed.xml'
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if url == index:
            return httpx.Response(200, text='<sitemapindex>' + ''.join(
                f'<sitemap><loc>{u}</loc></sitemap>' for u in children) + '</sitemapindex>')
        if url in children:
            i = children.index(url)
            return httpx.Response(200, text=f'<urlset><url><loc>{ROOT}archive/story-{i}</loc></url></urlset>')
        if url == feed:
            return httpx.Response(200, text=f'<rss version="2.0"><channel><title>News</title>'
                f'<item><title>Recent news</title><link>{ROOT}news/current</link>'
                '<pubDate>Fri, 04 Dec 2026 19:00:00 GMT</pubDate></item></channel></rss>')
        raise AssertionError(url)

    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [index, feed], AccessPolicy(ROOT, allowed=True),
                                        now=NOW, max_sources=30, prefer_wordpress=optimized)
        assert not client.resource_limited
    assert len(set(calls).intersection(children)) == (3 if optimized else 20)
    assert any(a.url == ROOT+'news/current' for a in result.articles)
    assert len([e for e in result.edges if e.relation == 'sitemap_child']) == 20
    assert result.truncated is optimized
    if optimized:
        assert any('sampled undated sitemap siblings' in error for error in result.errors)


@pytest.mark.asyncio
async def test_sampling_preserves_fresh_query_sitemap_children():
    index = ROOT + 'sitemap.xml'
    children = [index + '?page=' + str(i) for i in range(1, 21)]
    fresh = children[-1]
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if url == index:
            return httpx.Response(200, text='<sitemapindex>' + ''.join(
                f'<sitemap><loc>{u}</loc>' + ('<lastmod>2026-12-04T19:00:00Z</lastmod>' if u == fresh else '')
                + '</sitemap>' for u in children) + '</sitemapindex>')
        return httpx.Response(200, text=f'<urlset><url><loc>{ROOT}archive/story</loc></url></urlset>')

    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_sources(client, [index], AccessPolicy(ROOT, allowed=True),
                                        now=NOW, max_sources=30, prefer_wordpress=True)
    assert fresh in calls
    assert result.truncated
    assert len(calls) < 21
