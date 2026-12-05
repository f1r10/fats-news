from datetime import datetime, timezone

import httpx
import pytest

from fats_news.brain.store import BrainStore

from fats_news.core.models import ScanMode

from fats_news.engine import NewsEngine


ROOT = "https://example.com/"

WWW = "https://www.example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


class RedirectNewsSite:

    def __init__(
        self,
        *,
        homepage_only=False,
        forbidden=False,
    ):

        self.homepage_only = homepage_only
        self.forbidden = forbidden
        self.calls = []

    async def handler(self, request):

        self.calls.append(str(request.url))

        path = request.url.path

        if request.url.host == "example.com":

            if (
                self.homepage_only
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

            if self.forbidden:
                return httpx.Response(403)

            return httpx.Response(
                200,

                text=(
                    "User-agent: *\n"
                    "Disallow: /private/\n"
                    f"Sitemap: {WWW}news.xml"
                ),
            )

        if path == "/":

            return httpx.Response(
                200,
                text="<html>News portal</html>",
            )

        if path == "/news.xml":

            return httpx.Response(
                200,

                text=f"""
                <urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
                  <url>
                    <loc>{WWW}news/1</loc>
                    <news:news>
                      <news:publication_date>
                        2026-12-04T11:00:00Z
                      </news:publication_date>
                      <news:title>News title</news:title>
                    </news:news>
                  </url>
                </urlset>
                """,
            )

        return httpx.Response(404)


def make_engine(tmp_path, site):

    return NewsEngine(
        brain=BrainStore(
            tmp_path / "brain.sqlite3"
        ),

        transport=httpx.MockTransport(
            site.handler
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "homepage_only",
    [False, True],
)
async def test_canonical_cold_and_warm(
    tmp_path,
    homepage_only,
):

    site = RedirectNewsSite(
        homepage_only=homepage_only
    )

    engine = make_engine(
        tmp_path, site
    )

    cold = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert cold.report.mode == ScanMode.COLD

    assert cold.report.target_url == WWW

    assert len(cold.report.confirmed) == 1

    assert cold.brain_saved

    assert engine.brain.get_alias(ROOT) == WWW

    assert engine.brain.load(ROOT) == (
        engine.brain.load(WWW)
    )

    assert engine.brain.stats()["sites"] == 1

    site.calls.clear()

    restarted = make_engine(
        tmp_path, site
    )

    warm = await restarted.scan(
        ROOT,
        now=NOW,
    )

    assert warm.report.mode == ScanMode.FAST

    assert len(warm.report.confirmed) == 1

    assert warm.report.metrics.http_requests == 2

    assert site.calls == [
        WWW + "robots.txt",
        WWW + "news.xml",
    ]


@pytest.mark.asyncio
async def test_forbidden_canonical_origin(tmp_path):

    site = RedirectNewsSite(
        forbidden=True
    )

    engine = make_engine(
        tmp_path, site
    )

    result = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert not result.report.confirmed

    assert not result.brain_saved

    assert engine.brain.get_alias(ROOT) is None

    assert site.calls == [
        ROOT + "robots.txt",
        WWW + "robots.txt",
    ]


@pytest.mark.asyncio
async def test_no_learn_preserves_alias_memory(tmp_path):

    site = RedirectNewsSite()

    engine = make_engine(
        tmp_path, site
    )

    result = await engine.scan(
        ROOT,
        now=NOW,
        no_learn=True,
    )

    assert len(result.report.confirmed) == 1

    assert not result.brain_saved

    assert engine.brain.get_alias(ROOT) is None

    assert engine.brain.stats()["sites"] == 0


@pytest.mark.asyncio
async def test_forced_cold_does_not_change_alias(tmp_path):

    site = RedirectNewsSite()

    engine = make_engine(
        tmp_path, site
    )

    first = await engine.scan(
        ROOT,
        now=NOW,
    )

    cold = await engine.scan(
        ROOT,
        now=NOW,
        force_cold=True,
    )

    assert cold.report.mode == ScanMode.COLD

    assert not cold.brain_saved

    assert engine.brain.get_alias(ROOT) == WWW

    assert engine.brain.load(ROOT) == first.profile


@pytest.mark.asyncio
async def test_warm_robots_policy_is_fresh(tmp_path):

    site = RedirectNewsSite()

    engine = make_engine(
        tmp_path, site
    )

    await engine.scan(
        ROOT,
        now=NOW,
    )

    site.forbidden = True

    site.calls.clear()

    result = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert not result.report.confirmed

    assert site.calls == [
        WWW + "robots.txt"
    ]
