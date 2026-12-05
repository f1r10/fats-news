from datetime import datetime, timezone

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.core.client import HTTPClient
from fats_news.core.models import ScanMode, SourceKind
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources
from fats_news.engine import NewsEngine
from fats_news.parsers.registry import ParserRegistry


ROOT = "https://example.com/"
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


def test_https_sitemap_namespace():

    result = ParserRegistry().parse(
        b'''
        <urlset xmlns="https://www.sitemaps.org/schemas/sitemap/0.9">
            <url><loc>https://example.com/news/1</loc></url>
        </urlset>
        ''',
        ROOT,
    )

    assert result.kind == SourceKind.URL_SITEMAP
    assert result.links == [ROOT + "news/1"]


@pytest.mark.asyncio
async def test_news_priority_before_source_budget():

    async def handler(request):
        return httpx.Response(200, text="<urlset/>")

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_sources(
            client,
            [
                ROOT + "archive-2015.xml",
                ROOT + "archive-2016.xml",
                ROOT + "news-sitemap.xml",
            ],
            AccessPolicy(root_url=ROOT, allowed=True),
            now=NOW,
            max_sources=1,
        )

    assert result.executed_urls == [
        ROOT + "news-sitemap.xml"
    ]

    assert result.truncated


@pytest.mark.asyncio
@pytest.mark.parametrize("use_sitemap", [False, True])
async def test_html_fallback_is_learned(tmp_path, use_sitemap):

    async def handler(request):

        path = request.url.path

        if path == "/robots.txt":
            return httpx.Response(
                200,
                text=(
                    "User-agent: *\nDisallow:\n"
                    f"Sitemap: {ROOT}sitemap.xml"
                ),
            )

        if path == "/sitemap.xml":

            entries = ""

            if use_sitemap:
                entries = "".join(
                    f"<url><loc>{ROOT}news/{i}</loc></url>"
                    for i in range(3)
                )

            return httpx.Response(
                200,
                text=f"<urlset>{entries}</urlset>",
            )

        if path == "/":

            links = ""

            if not use_sitemap:
                links = "".join(
                    f'<article><h2><a href="/news/{i}">'
                    f'Latest news article {i}'
                    '</a></h2></article>'
                    for i in range(3)
                )

            return httpx.Response(
                200,
                text=f"<html><body>{links}</body></html>",
            )

        if path.startswith("/news/"):

            return httpx.Response(
                200,
                text='''
                <html><head>
                  <meta property="og:type" content="article">
                  <meta property="article:published_time"
                        content="2026-12-04T11:00:00Z">
                </head><body><h1>News</h1></body></html>
                ''',
            )

        return httpx.Response(404)

    path = tmp_path / "brain.sqlite3"
    transport = httpx.MockTransport(handler)

    engine = NewsEngine(
        brain=BrainStore(path),
        transport=transport,
    )

    cold = await engine.scan(ROOT, now=NOW)

    assert cold.report.mode == ScanMode.COLD
    assert len(cold.report.confirmed) == 3
    assert cold.brain_saved

    assert any(
        item.kind == SourceKind.HTML_LISTING
        for item in cold.profile.primary_sources
    )

    restarted = NewsEngine(
        brain=BrainStore(path),
        transport=transport,
    )

    warm = await restarted.scan(ROOT, now=NOW)

    assert warm.report.mode == ScanMode.FAST
    assert len(warm.report.confirmed) == 3

    assert (
        warm.report.metrics.http_requests
        < cold.report.metrics.http_requests
    )
