from datetime import datetime, timedelta, timezone

import pytest

from fats_news.brain.compiler import compile_strategy

from fats_news.brain.models import PlanRole

from fats_news.brain.store import (
    BrainStore,
    ProfileLimitExceeded,
    encode_profile,
)

from fats_news.core.models import (
    Article,
    SourceKind,
)

from fats_news.discovery.sources import (
    SourceDiscovery,
    SourceObservation,
    SourceEdge,
)


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def article(
    number,
    age=1,
    language="az",
):

    return Article(
        url=ROOT + f"articles/item-{number}",
        published_at=NOW - timedelta(hours=age),
        metadata={"language": language},
    )


def source(
    name,
    articles,
    *,
    kind=SourceKind.NEWS_SITEMAP,
    parser_id="news_xml",
    latency=100,
    success=True,
):

    url = ROOT + name

    observation = SourceObservation(
        url=url,
        final_url=url,
        success=success,
        kind=kind,
        parser_id=parser_id,
        parser_version=1,
        structure_signature=f"test:{parser_id}",
        duration_ms=latency,
        articles_found=len(articles),
    )

    return observation, articles


def discovery(*sources, edges=()):

    return SourceDiscovery(
        observations=[
            observation
            for observation, _ in sources
        ],

        source_articles={
            observation.url: articles
            for observation, articles in sources
        },

        edges=list(edges),
    )


def compile_result(result, hours=24):

    return compile_strategy(
        ROOT,
        result,
        checked_at=NOW,
        hours=hours,
        duration_ms=500,
    )


def test_redundant_source_becomes_fallback():

    items = [
        article(i)
        for i in range(10)
    ]

    result = discovery(
        source(
            "fast.xml",
            items,
            latency=50,
        ),
        source(
            "slow.xml",
            items,
            latency=500,
        ),
    )

    profile = compile_result(result)

    assert len(profile.primary_sources) == 1

    assert profile.primary_sources[0].url == (
        ROOT + "fast.xml"
    )

    fallback = profile.fallback_sources[0]

    assert fallback.url == ROOT + "slow.xml"

    assert fallback.mean_unique_yield == 0

    assert fallback.mean_overlap_ratio == 1.0


def test_complementary_languages_are_preserved():

    result = discovery(
        source(
            "az.xml",
            [article(i, language="az") for i in range(10)],
        ),
        source(
            "ru.xml",
            [article(i, language="ru") for i in range(10, 20)],
        ),
    )

    profile = compile_result(result)

    assert len(profile.primary_sources) == 2

    assert sum(
        plan.mean_unique_yield
        for plan in profile.primary_sources
    ) == 20

    groups = {
        group
        for plan in profile.primary_sources
        for group in plan.coverage_groups
    }

    assert groups == {
        "language:az",
        "language:ru",
    }


def test_inventory_and_archive_roles():

    result = discovery(
        source(
            "news.xml",
            [article(1)],
        ),
        source(
            "sitemap.xml",
            [],
            kind=SourceKind.SITEMAP_INDEX,
            parser_id="sitemap_index",
        ),
        source(
            "archive.xml",
            [],
            kind=SourceKind.URL_SITEMAP,
            parser_id="url_sitemap",
        ),
        edges=[
            SourceEdge(
                parent_url=ROOT + "sitemap.xml",
                child_url=ROOT + "news.xml",
                relation="sitemap_child",
            ),
        ],
    )

    profile = compile_result(result)

    roles = {
        plan.url: plan.role
        for plan in profile.sources
    }

    assert roles[ROOT + "news.xml"] == (
        PlanRole.PRIMARY
    )

    assert roles[ROOT + "sitemap.xml"] == (
        PlanRole.INVENTORY
    )

    assert roles[ROOT + "archive.xml"] == (
        PlanRole.EXPLORATION
    )

    assert profile.primary_sources[0].parent_url == (
        ROOT + "sitemap.xml"
    )


def test_publication_window_controls_strategy():

    result = discovery(
        source(
            "recent.xml",
            [article(1, age=2)],
        ),
        source(
            "older.xml",
            [article(2, age=30)],
        ),
    )

    short = compile_result(
        result,
        hours=24,
    )

    long = compile_result(
        result,
        hours=48,
    )

    assert len(short.primary_sources) == 1
    assert len(long.primary_sources) == 2


def test_pagination_is_compiled_as_one_strategy():

    result = discovery(
        source(
            "feed.json",
            [article(1)],
            kind=SourceKind.JSON_API,
            parser_id="json_feed",
        ),
        source(
            "feed-page-2.json",
            [article(2)],
            kind=SourceKind.JSON_API,
            parser_id="json_feed",
        ),
        edges=[
            SourceEdge(
                parent_url=ROOT + "feed.json",
                child_url=ROOT + "feed-page-2.json",
                relation="pagination",
            ),
        ],
    )

    profile = compile_result(result)

    assert len(profile.sources) == 1

    plan = profile.primary_sources[0]

    assert plan.url == ROOT + "feed.json"

    assert plan.pagination_mode == (
        "follow_next_link"
    )

    assert plan.mean_unique_yield == 2


def test_strategy_persistence_without_articles(tmp_path):

    result = discovery(
        source(
            "news.xml",
            [
                article(i)
                for i in range(1000)
            ],
        ),
    )

    profile = compile_result(result)

    encoded = encode_profile(profile)

    assert "/articles/item-" not in encoded

    assert len(encoded.encode()) < 4096

    path = tmp_path / "brain.sqlite3"

    saved = BrainStore(path).save(
        profile,
        now=NOW,
    )

    loaded = BrainStore(path).load(ROOT)

    assert loaded == saved

    assert loaded.primary_sources[0].mean_unique_yield == (
        1000
    )


def test_unverified_coverage_is_not_claimed():

    result = discovery(
        source(
            "news.xml",
            [article(1)],
        ),
    )

    profile = compile_result(result)

    assert profile.coverage_estimate is None

    assert profile.last_audit_at is None

    assert profile.confidence == 0.0


def test_failed_source_is_not_primary():

    result = discovery(
        source(
            "failed.xml",
            [],
            success=False,
        ),
        source(
            "working.xml",
            [article(1)],
        ),
    )

    profile = compile_result(result)

    assert len(profile.primary_sources) == 1

    assert profile.primary_sources[0].url == (
        ROOT + "working.xml"
    )


def test_compiler_respects_configured_limits(
    monkeypatch,
):

    monkeypatch.setenv(
        "FAST_NEWS_BRAIN_MAX_SOURCES",
        "1",
    )

    result = discovery(
        source("az.xml", [article(1)]),
        source("ru.xml", [article(2)]),
    )

    with pytest.raises(ProfileLimitExceeded):

        compile_result(result)


def test_compiler_is_domain_independent():

    for domain in (
        "portal-one.example",
        "portal-two.example",
    ):

        root = f"https://{domain}/"

        source_url = root + "latest.xml"

        result = SourceDiscovery(
            observations=[
                SourceObservation(
                    url=source_url,
                    success=True,
                    kind=SourceKind.NEWS_SITEMAP,
                    parser_id="news_xml",
                    parser_version=1,
                    duration_ms=100,
                )
            ],
            source_articles={
                source_url: [
                    Article(
                        url=root + "news/1",
                        published_at=NOW,
                    )
                ]
            },
        )

        profile = compile_strategy(
            root,
            result,
            checked_at=NOW,
        )

        assert len(profile.primary_sources) == 1

        assert profile.primary_sources[0].url == (
            source_url
        )
