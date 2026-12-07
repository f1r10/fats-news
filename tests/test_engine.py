from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fats_news.brain.store import BrainStore

from fats_news.core.models import Article, ScanMode

from fats_news.engine import NewsEngine

from fats_news.parsers.merge import merge_articles


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


class FakeNewsSite:

    def __init__(self):

        self.now = NOW

        self.calls = []

        self.generation = 1

        self.new_source = False

        self.fail_primary = False

    async def handler(self, request):

        path = request.url.path

        self.calls.append(path)

        if path == "/robots.txt":

            return httpx.Response(
                200,

                text=(
                    "User-agent: *\n"
                    "Sitemap: "
                    f"{ROOT}sitemap.xml\n"
                ),
            )

        if path == "/":

            return httpx.Response(
                200,

                text="<html>News portal</html>",
            )

        if path == "/sitemap.xml":

            paths = [
                "news-az.xml",
                "news-ru.xml",
            ]

            paths.extend(
                f"archive-{i}.xml"
                for i in range(20)
            )

            if self.new_source:

                paths.append("news-extra.xml")

            children = "".join(
                f"<sitemap><loc>{ROOT}{item}</loc>"
                f"</sitemap>"
                for item in paths
            )

            return httpx.Response(
                200,

                text=(
                    "<sitemapindex>"
                    + children
                    + "</sitemapindex>"
                ),
            )

        if path.startswith("/archive-"):

            return httpx.Response(
                200,

                text="<urlset/>",
            )

        if path.startswith("/news-"):

            if (
                self.fail_primary
                and path == "/news-az.xml"
            ):

                return httpx.Response(404)

            language = path.removeprefix(
                "/news-"
            ).removesuffix(".xml")

            date = (
                self.now - timedelta(hours=1)
            ).isoformat()

            article = (
                f"{ROOT}article/"
                f"{self.generation}/{language}"
            )

            return httpx.Response(
                200,

                text=f"""
                <urlset
                  xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
                  <url>
                    <loc>{article}</loc>
                    <news:news>
                      <news:publication_date>
                        {date}
                      </news:publication_date>
                      <news:title>
                        News {language}
                      </news:title>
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
async def test_cold_scan_learns_strategy(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    result = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert result.report.mode == ScanMode.COLD

    assert len(result.report.confirmed) == 2

    assert result.brain_saved

    assert len(result.profile.primary_sources) == 2

    assert result.report.metrics.http_requests == 25


@pytest.mark.asyncio
async def test_denied_source_keeps_partial_results_without_learning(tmp_path):
    site = FakeNewsSite()
    original = site.handler

    async def handler(request):
        if request.url.path == "/news-az.xml":
            return httpx.Response(403)
        return await original(request)

    engine = NewsEngine(
        brain=BrainStore(tmp_path / "brain.sqlite3"),
        transport=httpx.MockTransport(handler),
    )
    result = await engine.scan(ROOT, now=NOW)
    assert result.report.status == "access_denied"
    assert result.report.incomplete
    assert len(result.report.confirmed) == 1
    assert not result.brain_saved
    assert engine.brain.load(ROOT) is None


@pytest.mark.asyncio
async def test_warm_scan_skips_archives(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    cold = await engine.scan(
        ROOT,
        now=NOW,
    )

    site.calls.clear()

    warm = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert warm.report.mode == ScanMode.FAST

    assert len(warm.report.confirmed) == 2

    assert "/" not in site.calls

    assert not any(
        path.startswith("/archive-")
        for path in site.calls
    )

    assert warm.report.metrics.http_requests == 4

    assert (
        cold.report.metrics.http_requests
        / warm.report.metrics.http_requests
        > 5
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [30, 120])
async def test_restart_and_fresh_news(
    tmp_path,
    days,
):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    await engine.scan(
        ROOT,
        now=NOW,
    )

    site.now += timedelta(days=days)

    site.generation = 2

    site.calls.clear()

    restarted = make_engine(
        tmp_path,
        site,
    )

    result = await restarted.scan(
        ROOT,
        now=site.now,
    )

    assert result.report.mode == ScanMode.FAST

    assert result.report.metrics.http_requests == 4

    assert len(result.report.confirmed) == 2

    assert all(
        "/article/2/" in article.url
        for article in result.report.confirmed
    )

    assert result.profile.scans == 2


@pytest.mark.asyncio
async def test_inventory_change_triggers_recovery(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    await engine.scan(
        ROOT,
        now=NOW,
    )

    site.new_source = True

    result = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert result.report.mode == ScanMode.RECOVERY

    assert len(result.report.confirmed) == 3

    assert len(result.profile.primary_sources) == 3


@pytest.mark.asyncio
async def test_primary_failure_preserves_profile(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    await engine.scan(
        ROOT,
        now=NOW,
    )

    site.fail_primary = True

    result = await engine.scan(
        ROOT,
        now=NOW,
    )

    assert result.report.mode == ScanMode.RECOVERY

    assert len(result.report.confirmed) == 1

    assert any(
        source.url.endswith("news-az.xml")
        for source in result.profile.sources
    )


@pytest.mark.asyncio
async def test_forced_audit(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    await engine.scan(
        ROOT,
        now=NOW,
    )

    result = await engine.scan(
        ROOT,

        now=NOW,

        force_audit=True,
    )

    assert result.audit is not None

    assert result.audit.passed

    assert result.audit.recall == 1.0

    assert result.profile.coverage_estimate == 1.0


@pytest.mark.asyncio
async def test_forced_cold_does_not_overwrite_brain(tmp_path):

    site = FakeNewsSite()

    engine = make_engine(
        tmp_path,
        site,
    )

    first = await engine.scan(
        ROOT,
        now=NOW,
    )

    second = await engine.scan(
        ROOT,

        now=NOW,

        force_cold=True,
    )

    assert second.report.mode == ScanMode.COLD

    assert not second.brain_saved

    assert engine.brain.load(ROOT) == first.profile


def test_duplicate_articles_are_merged():

    articles = [
        Article(
            url=ROOT + "news/1",
            published_at=NOW,
        ),

        Article(
            url=ROOT + "news/1",
            title="News title",
            published_at=NOW,
        ),
    ]

    result = merge_articles(articles)

    assert len(result) == 1

    assert result[0].title == "News title"


def test_conflicting_dates_are_not_confirmed():

    result = merge_articles([
        Article(
            url=ROOT + "news/1",
            published_at=NOW,
        ),

        Article(
            url=ROOT + "news/1",
            published_at=NOW - timedelta(hours=2),
        ),
    ])

    assert result[0].published_at is None

    assert result[0].metadata[
        "publication_conflict"
    ]


class TemporalNewsSite(FakeNewsSite):

    horizon_hours = 47.5

    async def handler(self, request):

        response = await super().handler(request)

        path = request.url.path

        if (
            not path.startswith("/news-")
            or response.status_code != 200
        ):
            return response

        oldest = (
            self.now
            - timedelta(hours=self.horizon_hours)
        ).isoformat()

        name = path.removeprefix("/").removesuffix(".xml")

        extra = f"""
        <url>
          <loc>{ROOT}older/{name}</loc>
          <news:news>
            <news:publication_date>
              {oldest}
            </news:publication_date>
            <news:title>Older news</news:title>
          </news:news>
        </url>
        """

        body = response.text.replace(
            "</urlset>",
            extra + "</urlset>",
        )

        return httpx.Response(
            200,
            text=body,
        )


@pytest.mark.asyncio
async def test_24_to_48_hours_stays_fast(tmp_path):

    site = TemporalNewsSite()

    engine = make_engine(tmp_path, site)

    cold = await engine.scan(
        ROOT,
        hours=24,
        now=NOW,
    )

    assert len(cold.report.confirmed) == 2

    site.calls.clear()

    warm = await engine.scan(
        ROOT,
        hours=48,
        now=NOW,
    )

    assert warm.report.mode == ScanMode.FAST

    assert warm.report.metrics.http_requests == 4

    assert len(warm.report.confirmed) == 4

    assert "/" not in site.calls


@pytest.mark.asyncio
async def test_live_horizon_shrink_requires_recovery(tmp_path):

    site = TemporalNewsSite()

    engine = make_engine(tmp_path, site)

    await engine.scan(
        ROOT,
        hours=24,
        now=NOW,
    )

    site.horizon_hours = 12

    result = await engine.scan(
        ROOT,
        hours=48,
        now=NOW,
    )

    assert result.report.mode == ScanMode.RECOVERY

    assert (
        "extended_window_requires_verification"
        in result.reasons
    )


@pytest.mark.asyncio
async def test_72_hours_exceeds_observed_horizon(tmp_path):

    site = TemporalNewsSite()

    engine = make_engine(tmp_path, site)

    await engine.scan(
        ROOT,
        hours=24,
        now=NOW,
    )

    result = await engine.scan(
        ROOT,
        hours=72,
        now=NOW,
    )

    assert result.report.mode == ScanMode.RECOVERY


@pytest.mark.asyncio
async def test_48_hours_after_120_days(tmp_path):

    site = TemporalNewsSite()

    engine = make_engine(tmp_path, site)

    await engine.scan(
        ROOT,
        hours=24,
        now=NOW,
    )

    site.now += timedelta(days=120)

    site.generation = 2

    restarted = make_engine(tmp_path, site)

    result = await restarted.scan(
        ROOT,
        hours=48,
        now=site.now,
    )

    assert result.report.mode == ScanMode.FAST

    assert result.report.metrics.http_requests == 4

    assert len(result.report.confirmed) == 4


@pytest.mark.asyncio
async def test_no_learn_disables_source_snapshot_revalidation(tmp_path,monkeypatch):
    from fats_news.discovery.source_snapshot import snapshot_path
    monkeypatch.delenv("FAST_NEWS_DISABLE_SOURCE_CACHE",raising=False)
    site=FakeNewsSite();seen=[]
    async def handler(req):
        if req.url.path=="/sitemap.xml":
            seen.append(req.headers.get("if-none-match"))
            if seen[-1]=='"v1"':
                return httpx.Response(304,headers={"etag":'"v1"'})
            response=await site.handler(req)
            response.headers["etag"]='"v1"'
            return response
        return await site.handler(req)
    brain=BrainStore(tmp_path/"brain.sqlite3")
    engine=NewsEngine(brain=brain,transport=httpx.MockTransport(handler))
    await engine.scan(ROOT,now=NOW)
    primed=await engine.scan(ROOT,now=NOW)
    assert primed.report.mode==ScanMode.FAST
    path=snapshot_path(brain.db_path)
    assert path.is_file()
    seen.clear()
    uncached=await engine.scan(ROOT,now=NOW,no_learn=True)
    assert seen and all(v is None for v in seen)
    assert uncached.report.diagnostic_counts.get("source_snapshot_hits",0)==0
    seen.clear()
    cached=await engine.scan(ROOT,now=NOW)
    assert '"v1"' in seen
    assert cached.report.diagnostic_counts["source_snapshot_hits"]==1
    assert [(a.url,a.published_at) for a in uncached.report.confirmed]==[(a.url,a.published_at) for a in cached.report.confirmed]
