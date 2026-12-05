import json

from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.core.models import SourceKind
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import discover_sources
from fats_news.parsers.registry import ParserRegistry


ROOT = "https://example.com/"

ENDPOINT = (
    ROOT + "?rest_route=/wp/v2/posts&per_page=100"
    "&orderby=date&order=desc"
)

NOW = datetime(
    2026, 12, 4, 20, tzinfo=timezone.utc
)


def post(id, date):

    return {
        "id": id,
        "date_gmt": date,
        "link": ROOT + f"news/{id}",
        "title": {"rendered": f"News {id}"},
    }


def test_wordpress_utc_publication():

    parsed = ParserRegistry().parse(
        json.dumps([
            post(1, "2026-12-04T19:01:59")
        ]).encode(),
        ENDPOINT,
    )

    assert parsed.kind == SourceKind.JSON_API

    assert parsed.parser_id == "wordpress_posts"

    assert parsed.articles[0].published_at == datetime(
        2026, 12, 4, 19, 1, 59,
        tzinfo=timezone.utc,
    )


def test_wordpress_empty_result():

    parsed = ParserRegistry().parse(
        b"[]",
        ENDPOINT,
    )

    assert parsed.parser_id == "wordpress_posts"
    assert parsed.articles == []


@pytest.mark.asyncio
async def test_temporal_pagination():

    requests = []

    async def handler(request):

        page = int(request.url.params.get("page", 1))

        requests.append(page)

        data = {
            1: [
                post(1, "2026-12-04T19:00:00"),
                post(2, "2026-12-04T18:00:00"),
            ],
            2: [
                post(3, "2026-12-04T16:00:00"),
                post(4, "2026-12-02T16:00:00"),
            ],
        }

        return httpx.Response(
            200,
            json=data[page],
            headers={"X-WP-TotalPages": "1000"},
        )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await discover_sources(
            client,
            [ENDPOINT],
            AccessPolicy(
                root_url=ROOT,
                allowed=True,
            ),
            hours=24,
            now=NOW,
            max_sources=1,
        )

    assert requests == [1, 2]

    assert len(result.articles) == 4

    assert result.observations[0].recent_articles == 3

    assert result.executed_urls == [ENDPOINT]
