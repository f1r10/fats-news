import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.discovery.homepage import discover_homepage


@pytest.mark.asyncio
async def test_www_endpoint_recovery():

    requests = []

    async def handler(request):

        url = str(request.url)
        requests.append(url)

        if url == "https://example.com/robots.txt":

            return httpx.Response(
                200, text="User-agent: *\nDisallow:"
            )

        if url == "https://example.com/":

            return httpx.Response(
                200, text="<html><body></body></html>"
            )

        if url == "https://example.com/sitemap.xml":

            return httpx.Response(
                301,
                headers={
                    "Location":
                    "https://www.example.com/sitemap.xml"
                },
            )

        if url == "https://www.example.com/robots.txt":

            return httpx.Response(
                200,
                text=(
                    "User-agent: *\nDisallow:\n"
                    "Sitemap: https://www.example.com/sitemap.xml"
                ),
            )

        if url == "https://www.example.com/":

            return httpx.Response(
                200, text="<html><body></body></html>"
            )

        return httpx.Response(404)

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
        retries=0,
    ) as client:

        result = await discover_homepage(
            client,
            "https://example.com/",
        )

    assert result.policy.root_url == (
        "https://www.example.com/"
    )

    assert (
        "https://www.example.com/sitemap.xml"
        in result.sitemap_urls
    )

    assert (
        "https://www.example.com/robots.txt"
        in requests
    )


@pytest.mark.asyncio
async def test_unrelated_endpoint_redirect_rejected():

    requests = []

    async def handler(request):

        url = str(request.url)
        requests.append(url)

        if request.url.path == "/robots.txt":

            return httpx.Response(
                200, text="User-agent: *\nDisallow:"
            )

        if request.url.path == "/sitemap.xml":

            return httpx.Response(
                301,
                headers={
                    "Location":
                    "https://unrelated.test/sitemap.xml"
                },
            )

        return httpx.Response(
            200, text="<html><body></body></html>"
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
        retries=0,
    ) as client:

        result = await discover_homepage(
            client,
            "https://example.com/",
        )

    assert result.policy.root_url == "https://example.com/"

    assert not any(
        "unrelated.test" in url
        for url in requests
    )
