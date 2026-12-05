import httpx
import pytest

from fats_news.core.client import HTTPClient

from fats_news.discovery.homepage import (
    discover_homepage,
    discover_robots,
)


ROOT = "https://example.com/"
WWW = "https://www.example.com/"


@pytest.mark.asyncio
async def test_canonical_robots_policy():

    async def handler(request):

        if request.url.host == "example.com":

            return httpx.Response(
                301,
                headers={
                    "Location": WWW + "robots.txt"
                },
            )

        return httpx.Response(
            200,
            text=(
                "User-agent: *\n"
                "Disallow: /private/\n"
                f"Sitemap: {WWW}sitemap.xml"
            ),
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        policy = await discover_robots(
            client,
            ROOT,
        )

    assert policy.allowed

    assert policy.root_url == WWW

    assert policy.sitemap_urls == [
        WWW + "sitemap.xml"
    ]

    assert policy.permits(WWW + "news/1")

    assert not policy.permits(WWW + "private/1")

    assert not policy.permits(ROOT + "news/1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "homepage_only",
    [False, True],
)
async def test_canonical_homepage(homepage_only):

    calls = []

    async def handler(request):

        calls.append(str(request.url))

        path = request.url.path

        if request.url.host == "example.com":

            if (
                homepage_only
                and path == "/robots.txt"
            ):

                return httpx.Response(
                    200,
                    text="User-agent: *\nDisallow:",
                )

            return httpx.Response(
                301,
                headers={
                    "Location": WWW + path.lstrip("/")
                },
            )

        if path == "/robots.txt":

            return httpx.Response(
                200,

                text=(
                    "User-agent: *\n"
                    "Disallow:\n"
                    f"Sitemap: {WWW}sitemap.xml"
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

    assert result.policy.root_url == WWW

    assert result.final_url == WWW

    assert result.feed_urls == [
        WWW + "rss.xml"
    ]

    assert WWW + "sitemap.xml" in (
        result.candidate_urls
    )

    assert not result.errors

    # Robots must be checked before accessing
    # the canonical homepage.

    assert calls.index(
        WWW + "robots.txt"
    ) < calls.index(WWW)


@pytest.mark.asyncio
async def test_canonical_forbidden_is_respected():

    calls = []

    async def handler(request):

        calls.append(str(request.url))

        if request.url.host == "example.com":

            return httpx.Response(
                301,

                headers={
                    "Location": WWW + "robots.txt"
                },
            )

        return httpx.Response(403)

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_homepage(
            client,
            ROOT,
        )

    assert not result.policy.allowed

    assert not result.candidate_urls

    assert calls == [
        ROOT + "robots.txt",
        WWW + "robots.txt",
    ]
