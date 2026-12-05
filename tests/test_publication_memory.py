import asyncio
import json

from datetime import datetime, timezone

import httpx
import pytest

from fats_news.brain.models import SiteProfile
from fats_news.brain.store import (
    BrainStore,
    encode_profile,
    decode_profile,
)
from fats_news.core.publication_context import (
    bind_publication,
    isolated_publication_scan,
)
from fats_news.engine import NewsEngine
from fats_news.parsers.html_publication import resolve_publication


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 20,
    tzinfo=timezone.utc,
)

RAW = "2026-12-04 : 19:00:00"


def test_publication_profile_roundtrip():

    profile = SiteProfile(
        site_url=ROOT,
        publication_timezone="Asia/Baku",
        publication_calendar="gregorian",
    )

    restored = decode_profile(
        encode_profile(profile),
        revision=0,
    )

    assert restored.publication_timezone == "Asia/Baku"
    assert restored.publication_calendar == "gregorian"

    legacy = json.loads(encode_profile(profile))

    legacy.pop("publication_timezone")
    legacy.pop("publication_calendar")

    restored = decode_profile(
        json.dumps(legacy),
        revision=0,
    )

    assert restored.publication_timezone is None
    assert restored.publication_calendar is None


def test_invalid_publication_configuration():

    with pytest.raises(ValueError):

        encode_profile(
            SiteProfile(
                site_url=ROOT,
                publication_timezone="Invalid/Timezone",
            )
        )

    with pytest.raises(ValueError):

        encode_profile(
            SiteProfile(
                site_url=ROOT,
                publication_calendar="unknown",
            )
        )


@pytest.mark.asyncio
async def test_parallel_publication_context(monkeypatch):

    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES",
        raising=False,
    )

    monkeypatch.delenv(
        "FAST_NEWS_SITE_CALENDARS",
        raising=False,
    )

    @isolated_publication_scan
    async def worker(zone):

        bind_publication(
            ROOT,
            zone,
            "gregorian",
        )

        await asyncio.sleep(0)

        return resolve_publication(RAW, ROOT)

    baku, tokyo = await asyncio.gather(
        worker("Asia/Baku"),
        worker("Asia/Tokyo"),
    )

    assert baku.hour == 15
    assert tokyo.hour == 10

    assert resolve_publication(RAW, ROOT) is None


@pytest.mark.asyncio
async def test_persistent_publication_memory(
    tmp_path,
    monkeypatch,
):

    db = tmp_path / "brain.sqlite3"

    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"Asia/Baku"}',
    )

    monkeypatch.setenv(
        "FAST_NEWS_SITE_CALENDARS",
        '{"example.com":"gregorian"}',
    )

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

            return httpx.Response(
                200,
                text=(
                    "<urlset>"
                    f"<url><loc>{ROOT}news/1</loc></url>"
                    f"<url><loc>{ROOT}news/2</loc></url>"
                    "</urlset>"
                ),
            )

        if path == "/":

            return httpx.Response(
                200,
                text=(
                    '<article><h2>'
                    '<a href="/news/1">First news article</a>'
                    '</h2></article>'
                    '<article><h2>'
                    '<a href="/news/2">Second news article</a>'
                    '</h2></article>'
                ),
            )

        if path.startswith("/news/"):

            return httpx.Response(
                200,
                text=f'''
                <html>
                <head>
                  <meta property="og:type" content="article">
                  <meta property="article:published_time"
                        content="{RAW}">
                </head>
                <body><h1>News article</h1></body>
                </html>
                ''',
            )

        return httpx.Response(404)

    def engine():

        return NewsEngine(
            brain=BrainStore(db),
            transport=httpx.MockTransport(handler),
        )

    first = await engine().scan(
        ROOT,
        now=NOW,
    )

    assert len(first.report.confirmed) == 2
    assert first.brain_saved

    saved = BrainStore(db).load(ROOT)

    assert saved.publication_timezone == "Asia/Baku"
    assert saved.publication_calendar == "gregorian"

    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES",
        raising=False,
    )

    monkeypatch.delenv(
        "FAST_NEWS_SITE_CALENDARS",
        raising=False,
    )

    # Simulate a new process using persisted strategy.

    warm = await engine().scan(
        ROOT,
        now=NOW,
        no_learn=True,
    )

    assert len(warm.report.confirmed) == 2

    assert all(
        article.published_at.hour == 15
        for article in warm.report.confirmed
    )

    assert not warm.brain_saved

    # Override without modifying persisted strategy.

    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"Asia/Tokyo"}',
    )

    override = await engine().scan(
        ROOT,
        now=NOW,
        no_learn=True,
    )

    assert len(override.report.confirmed) == 2

    assert all(
        article.published_at.hour == 10
        for article in override.report.confirmed
    )

    assert (
        BrainStore(db).load(ROOT).publication_timezone
        == "Asia/Baku"
    )

    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES",
        raising=False,
    )

    # Forced COLD must ignore saved publication settings.

    cold = await engine().scan(
        ROOT,
        now=NOW,
        force_cold=True,
        no_learn=True,
    )

    assert not cold.report.confirmed

    assert any(
        article.published_at is None
        for article in cold.report.articles
    )

    assert BrainStore(db).load(ROOT).revision == saved.revision
