from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.core.models import SourceKind
from fats_news.discovery.homepage import (
    AccessPolicy,
    discover_homepage,
)
from fats_news.discovery.sources import (
    discover_sources,
)


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


NEWS_XML = b'''
<urlset
 xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
 xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
 <url>
   <loc>https://example.com/news/1</loc>
   <news:news>
     <news:publication_date>
       2026-12-04T10:00:00Z
     </news:publication_date>
     <news:title>Recent article</news:title>
   </news:news>
 </url>
</urlset>
'''


@pytest.mark.asyncio
async def test_homepage_and_robots_discovery():

    async def handler(request):

        if request.url.path == "/robots.txt":

            return httpx.Response(
                200,
                text=(
                    "User-agent: *\n"
                    "Disallow: /private/\n"
                    "Sitemap: https://example.com/sitemap.xml\n"
                ),
            )

        return httpx.Response(
            200,
            text="""
            <html>
              <head>
                <link rel="alternate"
                      type="application/rss+xml"
                      href="/rss.xml">

                <link rel="alternate"
                      type="application/atom+xml"
                      href="/atom.xml">

                <link rel="alternate"
                      type="application/rss+xml"
                      href="/private/feed.xml">

                <link rel="alternate"
                      type="application/rss+xml"
                      href="https://external.example/rss">
              </head>
            </html>
            """,
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_homepage(
            client,
            ROOT,
        )

    assert result.sitemap_urls == [
        ROOT + "sitemap.xml",
    ]

    assert result.feed_urls == [
        ROOT + "rss.xml",
        ROOT + "atom.xml",
    ]

    assert len(result.candidate_urls) == 3


@pytest.mark.asyncio
async def test_robots_denied():

    calls = []

    async def handler(request):

        calls.append(request.url.path)

        return httpx.Response(
            200,
            text=(
                "User-agent: *\n"
                "Disallow: /\n"
            ),
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_homepage(
            client,
            ROOT,
        )

    assert calls == ["/robots.txt"]

    assert result.candidate_urls == []

    assert not result.policy.permits(ROOT)


@pytest.mark.asyncio
async def test_robots_unavailable_is_conservative():

    calls = []

    async def handler(request):

        calls.append(request.url.path)

        return httpx.Response(
            503,
            headers={"Retry-After": "60"},
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_homepage(
            client,
            ROOT,
        )

    assert calls == ["/robots.txt"]

    assert not result.policy.allowed

    assert result.errors

    assert not result.candidate_urls


@pytest.mark.asyncio
async def test_fallback_candidates():

    async def handler(request):

        if request.url.path == "/robots.txt":

            return httpx.Response(404)

        return httpx.Response(
            200,
            text="<html><body>News</body></html>",
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_homepage(
            client,
            ROOT,
        )

    assert ROOT + "sitemap.xml" in result.candidate_urls

    assert ROOT + "rss.xml" in result.candidate_urls


@pytest.mark.asyncio
async def test_sitemap_graph_and_metrics():

    calls = []

    async def handler(request):

        path = request.url.path

        calls.append(path)

        if path == "/sitemap.xml":

            return httpx.Response(
                200,
                content=b"""
                <sitemapindex>
                  <sitemap>
                    <loc>/news.xml</loc>
                  </sitemap>
                  <sitemap>
                    <loc>/archive.xml</loc>
                  </sitemap>
                  <sitemap>
                    <loc>/news.xml</loc>
                  </sitemap>
                </sitemapindex>
                """,
            )

        if path == "/news.xml":

            return httpx.Response(
                200,
                content=NEWS_XML,
            )

        return httpx.Response(
            200,
            content=b"""
            <urlset>
              <url>
                <loc>/old-article</loc>
                <lastmod>2026-12-04T10:00:00Z</lastmod>
              </url>
            </urlset>
            """,
        )

    policy = AccessPolicy(
        root_url=ROOT,
        allowed=True,
    )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_sources(
            client,
            [ROOT + "sitemap.xml"],
            policy,
            now=NOW,
        )

        assert client.metrics.http_requests == 3

        assert client.metrics.parsed_documents == 3

    assert calls.count("/news.xml") == 1

    assert "/old-article" not in calls

    assert len(result.edges) == 2

    assert len(result.articles) == 1

    by_kind = {
        item.kind: item
        for item in result.observations
    }

    news = by_kind[SourceKind.NEWS_SITEMAP]

    assert news.recent_articles == 1

    assert news.dated_articles == 1

    assert news.parser_id == "news_xml"

    archive = by_kind[SourceKind.URL_SITEMAP]

    assert archive.items_found == 1

    assert archive.articles_found == 0

    assert archive.recent_articles == 0


@pytest.mark.asyncio
async def test_redirect_outside_scope_is_blocked():

    calls = []

    async def handler(request):

        calls.append(str(request.url))

        return httpx.Response(
            302,
            headers={
                "Location": "https://external.example/feed"
            },
        )

    policy = AccessPolicy(
        root_url=ROOT,
        allowed=True,
    )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_sources(
            client,
            [ROOT + "feed"],
            policy,
            now=NOW,
        )

    assert calls == [ROOT + "feed"]

    assert not result.observations[0].success

    assert result.errors


@pytest.mark.asyncio
async def test_source_budget_is_enforced():

    async def handler(request):

        return httpx.Response(
            200,
            content=b"""
            <sitemapindex>
              <sitemap><loc>/one.xml</loc></sitemap>
              <sitemap><loc>/two.xml</loc></sitemap>
            </sitemapindex>
            """,
        )

    policy = AccessPolicy(
        root_url=ROOT,
        allowed=True,
    )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_sources(
            client,
            [ROOT + "sitemap.xml"],
            policy,
            now=NOW,
            max_sources=1,
        )

        assert client.metrics.http_requests == 1

    assert result.truncated

    assert result.errors

    assert len(result.executed_urls) == 1


@pytest.mark.asyncio
async def test_plain_rss_directory_recognizes_advertised_category_feed_controls():
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nDisallow: /rss/feed/99/")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><body><a href="/rss">خدمة RSS</a></body></html>')
        assert req.url.path=="/rss"
        return httpx.Response(200,text='<html><body><a href="/rssfeed/25/news">News</a><button data-url="/rss/feed/35/egypt">Egypt</button><button data-url="/rss/feed/99/private">Private</button><button data-url="https://other.example/rss/feed/5/other">Other</button></body></html>')
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result=await discover_homepage(client,ROOT)
    assert set(result.feed_urls)=={ROOT+"rssfeed/25/news",ROOT+"rss/feed/35/egypt"}
    assert ROOT+"rss" not in result.candidate_urls
    assert calls==["/robots.txt","/","/rss"]


@pytest.mark.asyncio
async def test_deep_directory_can_keep_more_than_32_advertised_category_feeds():
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><a href="/rss">RSS</a></html>')
        assert req.url.path=="/rss"
        return httpx.Response(200,text="<html>"+"".join(f'<a href="/rss/feed/{i}/category">Feed</a>' for i in range(49))+"</html>")
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result=await discover_homepage(client,ROOT,feed_directory_limit=64)
    assert len(result.feed_urls)==49
    assert ROOT+"rss/feed/48/category" in result.feed_urls
