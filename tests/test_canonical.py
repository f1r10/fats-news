import httpx
import pytest

from fats_news.core.client import HTTPClient

from fats_news.discovery.canonical import (
    canonical_root,
    canonical_redirect_allowed,
    resolve_robots_origin,
)


@pytest.mark.parametrize(
    "source,target,expected",
    [
        (
            "https://example.com/",
            "https://www.example.com/",
            True,
        ),
        (
            "https://www.example.com/",
            "https://example.com/",
            True,
        ),
        (
            "http://example.com/",
            "https://example.com/",
            True,
        ),
        (
            "http://example.com/",
            "https://www.example.com/",
            True,
        ),
        (
            "https://example.com/",
            "http://example.com/",
            False,
        ),
        (
            "https://example.com/",
            "https://evil.example.net/",
            False,
        ),
        (
            "https://example.com/",
            "https://example.com.evil.net/",
            False,
        ),
        (
            "https://fr.example.com/",
            "https://www.example.com/",
            False,
        ),
        (
            "https://example.com/",
            "https://api.example.com/",
            False,
        ),
        (
            "https://example.com/",
            "https://www.example.com:8443/",
            False,
        ),
        (
            "https://example.com/",
            "https://user:pass@example.com/",
            False,
        ),
        (
            "https://example.com/",
            "file:///etc/passwd",
            False,
        ),
    ],
)
def test_redirect_policy(
    source,
    target,
    expected,
):

    assert canonical_redirect_allowed(
        source,
        target,
    ) == expected


def test_root_normalization():

    assert canonical_root(
        "https://EXAMPLE.com:443/news/1"
    ) == "https://example.com/"


def test_language_subdomain_is_preserved():

    assert canonical_root(
        "https://fr.example.com/news/1"
    ) == "https://fr.example.com/"


@pytest.mark.asyncio
async def test_real_www_redirect():

    requests = []

    async def handler(request):

        requests.append(str(request.url))

        if request.url.host == "example.com":

            return httpx.Response(
                301,

                headers={
                    "Location":
                    "https://www.example.com/robots.txt"
                },
            )

        return httpx.Response(
            200,

            text=(
                "User-agent: *\n"
                "Disallow: /private/\n"
                "Sitemap: "
                "https://www.example.com/sitemap.xml"
            ),
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await resolve_robots_origin(
            client,
            "https://example.com/",
        )

        assert client.metrics.http_requests == 2

    assert result.changed

    assert result.canonical_origin == (
        "https://www.example.com/"
    )

    assert result.response.status_code == 200

    assert len(requests) == 2


@pytest.mark.asyncio
async def test_already_canonical():

    async def handler(request):

        return httpx.Response(
            200,
            text="User-agent: *\nDisallow:",
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await resolve_robots_origin(
            client,
            "https://example.com/",
        )

        assert client.metrics.http_requests == 1

    assert not result.changed


@pytest.mark.asyncio
async def test_external_redirect_is_blocked():

    requests = []

    async def handler(request):

        requests.append(str(request.url))

        return httpx.Response(
            302,

            headers={
                "Location":
                "https://external.example.net/robots.txt"
            },
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        with pytest.raises(ValueError):

            await resolve_robots_origin(
                client,
                "https://example.com/",
            )

    # No request was sent to the unrelated domain.
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_alias_nonrobots_redirect_is_blocked():

    requests = []

    async def handler(request):

        requests.append(str(request.url))

        return httpx.Response(
            302,

            headers={
                "Location":
                "https://www.example.com/login"
            },
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        with pytest.raises(ValueError):

            await resolve_robots_origin(
                client,
                "https://example.com/",
            )

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_forbidden_response_is_not_bypassed():

    async def handler(request):

        return httpx.Response(403)

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await resolve_robots_origin(
            client,
            "https://example.com/",
        )

        assert client.metrics.http_requests == 1

    assert result.response.status_code == 403


@pytest.mark.asyncio
async def test_https_downgrade_chain_is_blocked():

    requests = []

    async def handler(request):

        requests.append(str(request.url))

        if request.url.scheme == "http":

            return httpx.Response(
                301,

                headers={
                    "Location":
                    "https://example.com/robots.txt"
                },
            )

        return httpx.Response(
            302,

            headers={
                "Location":
                "http://www.example.com/robots.txt"
            },
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        with pytest.raises(ValueError):

            await resolve_robots_origin(
                client,
                "http://example.com/",
            )

    assert len(requests) == 2
