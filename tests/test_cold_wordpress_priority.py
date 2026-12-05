from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 20,
    tzinfo=timezone.utc,
)

INDEX = ROOT + "sitemap.xml"

ARCHIVES = [
    ROOT + "post-sitemap.xml",
    ROOT + "post-sitemap2.xml",
    ROOT + "post-sitemap3.xml",
]


async def run_discovery(
    *,
    prefer=True,
    api_ok=True,
    sufficient=True,
    extra_source=False,
):

    requests = []

    children = list(ARCHIVES)

    if extra_source:
        children.append(ROOT + "news-sitemap.xml")

    async def handler(request):

        requests.append(str(request.url))

        if request.url.params.get("rest_route"):

            if not api_ok:
                return httpx.Response(503)

            older = (
                "2026-12-02T10:00:00"
                if sufficient
                else "2026-12-04T10:00:00"
            )

            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "date_gmt": "2026-12-04T19:00:00",
                        "link": ROOT + "news/1",
                        "title": {"rendered": "Recent news"},
                    },
                    {
                        "id": 2,
                        "date_gmt": older,
                        "link": ROOT + "news/2",
                        "title": {"rendered": "Older news"},
                    },
                ],
                headers={"X-WP-TotalPages": "1"},
            )

        if str(request.url) == INDEX:

            entries = "".join(
                f"<sitemap><loc>{url}</loc></sitemap>"
                for url in children
            )

            return httpx.Response(
                200,
                text=(
                    '<sitemapindex xmlns="'
                    'http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + entries
                    + "</sitemapindex>"
                ),
            )

        return httpx.Response(
            200,
            text=(
                '<urlset xmlns="'
                'http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<url><loc>{ROOT}news/3</loc></url>"
                "</urlset>"
            ),
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
        retries=0,
    ) as client:

        result = await discover_sources(
            client,
            [INDEX],
            AccessPolicy(
                root_url=ROOT,
                allowed=True,
            ),
            hours=24,
            now=NOW,
            max_sources=12,
            prefer_wordpress=prefer,
        )

    return result, requests


@pytest.mark.asyncio
async def test_api_runs_before_archives():

    result, requests = await run_discovery()

    assert len(requests) == 2
    assert requests[0] == INDEX
    assert "rest_route=" in requests[1]

    assert len(result.articles) == 2
    assert len(result.edges) == 3
    assert result.truncated


@pytest.mark.asyncio
async def test_failed_api_preserves_archive_expansion():

    result, requests = await run_discovery(
        api_ok=False
    )

    assert all(url in requests for url in ARCHIVES)
    assert requests.count(INDEX) == 1


@pytest.mark.asyncio
async def test_insufficient_horizon_preserves_archives():

    result, requests = await run_discovery(
        sufficient=False
    )

    assert all(url in requests for url in ARCHIVES)


@pytest.mark.asyncio
async def test_audit_and_independent_source_preserved():

    result, requests = await run_discovery(
        prefer=False
    )

    assert all(url in requests for url in ARCHIVES)

    assert not any(
        "rest_route=" in url
        for url in requests
    )

    result, requests = await run_discovery(
        extra_source=True
    )

    assert ROOT + "news-sitemap.xml" in requests
    assert not any(
        url in requests for url in ARCHIVES
    )
