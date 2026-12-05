import asyncio

import httpx
import pytest

from fats_news.core.client import (
    HTTPClient,
    ResponseTooLarge,
    RedirectLimitExceeded,
)

from fats_news.core.models import ScanMetrics


@pytest.mark.asyncio
async def test_http_success():

    async def handler(request):
        return httpx.Response(
            200,
            content=b"hello",
        )

    metrics = ScanMetrics()

    async with HTTPClient(
        metrics=metrics,
        transport=httpx.MockTransport(handler),
    ) as client:

        response = await client.get(
            "https://example.com/news"
        )

    assert response.ok
    assert response.status_code == 200
    assert response.content == b"hello"
    assert metrics.http_requests == 1
    assert metrics.downloaded_bytes == 5


@pytest.mark.asyncio
async def test_redirect():

    async def handler(request):

        if request.url.path == "/old":
            return httpx.Response(
                301,
                headers={"location": "/new"},
            )

        return httpx.Response(
            200,
            content=b"redirected",
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        response = await client.get(
            "https://example.com/old"
        )

        assert client.metrics.http_requests == 2

    assert response.url == "https://example.com/new"
    assert response.content == b"redirected"


@pytest.mark.asyncio
async def test_retry_temporary_failure():

    calls = 0

    async def handler(request):
        nonlocal calls

        calls += 1

        if calls == 1:
            return httpx.Response(503)

        return httpx.Response(
            200,
            content=b"recovered",
        )

    async with HTTPClient(
        retry_delay=0,
        transport=httpx.MockTransport(handler),
    ) as client:

        response = await client.get(
            "https://example.com"
        )

    assert response.status_code == 200
    assert calls == 2


@pytest.mark.asyncio
async def test_rate_limit_is_not_retried():

    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1

        return httpx.Response(
            429,
            headers={"retry-after": "60"},
        )

    async with HTTPClient(
        retry_delay=0,
        transport=httpx.MockTransport(handler),
    ) as client:

        response = await client.get(
            "https://example.com"
        )

    assert response.status_code == 429
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_after_is_respected():

    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1

        return httpx.Response(
            503,
            headers={"retry-after": "120"},
        )

    async with HTTPClient(
        retry_delay=0,
        transport=httpx.MockTransport(handler),
    ) as client:

        response = await client.get(
            "https://example.com"
        )

    assert response.status_code == 503
    assert calls == 1


@pytest.mark.asyncio
async def test_response_size_limit():

    async def handler(request):
        return httpx.Response(
            200,
            content=b"x" * 100,
        )

    async with HTTPClient(
        max_response_bytes=50,
        transport=httpx.MockTransport(handler),
    ) as client:

        with pytest.raises(ResponseTooLarge):
            await client.get(
                "https://example.com"
            )


@pytest.mark.asyncio
async def test_per_host_concurrency():

    active = 0
    peak = 0

    async def handler(request):
        nonlocal active, peak

        active += 1
        peak = max(peak, active)

        try:
            await asyncio.sleep(0.01)
            return httpx.Response(200)
        finally:
            active -= 1

    async with HTTPClient(
        global_concurrency=10,
        per_host_concurrency=3,
        transport=httpx.MockTransport(handler),
    ) as client:

        await asyncio.gather(
            *[
                client.get(
                    f"https://example.com/{i}"
                )
                for i in range(12)
            ]
        )

    assert peak == 3


@pytest.mark.asyncio
async def test_global_concurrency():

    active = 0
    peak = 0

    async def handler(request):
        nonlocal active, peak

        active += 1
        peak = max(peak, active)

        try:
            await asyncio.sleep(0.01)
            return httpx.Response(200)
        finally:
            active -= 1

    async with HTTPClient(
        global_concurrency=4,
        per_host_concurrency=3,
        transport=httpx.MockTransport(handler),
    ) as client:

        await asyncio.gather(
            *[
                client.get(
                    f"https://site{i}.example/news"
                )
                for i in range(16)
            ]
        )

    assert peak == 4


@pytest.mark.asyncio
async def test_redirect_limit():

    async def handler(request):
        return httpx.Response(
            302,
            headers={"location": "/loop"},
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        with pytest.raises(RedirectLimitExceeded):
            await client.get(
                "https://example.com"
            )


def test_invalid_url():

    with pytest.raises(ValueError):
        HTTPClient.validate_url(
            "file:///etc/passwd"
        )


def test_url_credentials_are_rejected():

    with pytest.raises(ValueError):
        HTTPClient.validate_url(
            "https://user:password@example.com"
        )
