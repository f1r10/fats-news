from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fats_news.brain.coverage import (
    CoverageConfig,
    validate_execution,
    audit_coverage,
    apply_coverage_audit,
)

from fats_news.brain.models import (
    SiteProfile,
    SourcePlan,
)

from fats_news.brain.store import (
    BrainStore,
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

SOURCE = ROOT + "news.xml"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def make_articles(numbers):

    return [
        Article(
            url=ROOT + f"articles/{number}",
            published_at=NOW - timedelta(hours=1),
        )
        for number in numbers
    ]


def make_profile():

    return SiteProfile(
        site_url=ROOT,

        learned_window_hours=24,

        sources=(
            SourcePlan(
                url=SOURCE,

                kind=SourceKind.NEWS_SITEMAP,

                parser_id="news_xml",

                parser_version=1,

                structure_signature="news:v1",
            ),
        ),
    )


def make_discovery(
    numbers=range(100),
    *,
    success=True,
    signature="news:v1",
):

    articles = make_articles(numbers)

    return SourceDiscovery(
        articles=articles,

        observations=[
            SourceObservation(
                url=SOURCE,

                final_url=SOURCE,

                success=success,

                kind=SourceKind.NEWS_SITEMAP,

                parser_id="news_xml",

                parser_version=1,

                structure_signature=signature,
            ),
        ],

        source_articles={
            SOURCE: articles,
        },
    )


def validate(discovery):

    return validate_execution(
        make_profile(),

        discovery,

        checked_at=NOW,
    )


def audit(candidate, reference):

    return audit_coverage(
        candidate,

        reference,

        checked_at=NOW,
    )


def test_healthy_execution():

    result = validate(
        make_discovery()
    )

    assert result.valid

    assert not result.requires_recovery

    assert result.confirmed_articles == 100

    assert result.date_quality == 1.0


def test_missing_source_requires_recovery():

    result = validate(
        SourceDiscovery()
    )

    assert not result.valid

    assert SOURCE in result.missing_sources


def test_failed_source_requires_recovery():

    result = validate(
        make_discovery(
            [],
            success=False,
        )
    )

    assert result.requires_recovery

    assert SOURCE in result.failed_sources


def test_structure_change_is_detected():

    result = validate(
        make_discovery(
            signature="news:v2",
        )
    )

    assert result.requires_recovery

    assert SOURCE in result.changed_sources


def test_low_publication_date_quality():

    discovery = make_discovery()

    for article in discovery.articles[:30]:

        article.published_at = None

    result = validate(discovery)

    assert not result.valid

    assert result.date_quality == 0.70


def test_empty_result_requires_verification():

    result = validate(
        make_discovery([])
    )

    assert result.requires_recovery

    assert "empty_recent_result" in result.reasons


def test_truncated_execution():

    discovery = make_discovery()

    discovery.truncated = True

    result = validate(discovery)

    assert result.requires_recovery

    assert "source_budget_exhausted" in result.reasons


def test_missing_pagination_is_detected():

    discovery = make_discovery()

    page = ROOT + "page-2.xml"

    discovery.edges.append(
        SourceEdge(
            parent_url=SOURCE,

            child_url=page,

            relation="pagination",
        )
    )

    result = validate(discovery)

    assert result.requires_recovery

    assert page in result.missing_sources


def test_99_percent_recall_passes():

    result = audit(
        make_discovery(range(99)),

        make_discovery(range(100)),
    )

    assert result.usable

    assert result.passed

    assert result.recall == 0.99

    assert result.missing_count == 1


def test_low_recall_fails():

    result = audit(
        make_discovery(range(90)),

        make_discovery(range(100)),
    )

    assert result.usable

    assert not result.passed

    assert result.recall == 0.90

    assert result.missing_count == 10


def test_empty_reference_is_not_perfect_coverage():

    result = audit(
        make_discovery([]),

        make_discovery([]),
    )

    assert not result.usable

    assert not result.passed

    assert result.recall is None


def test_failed_reference_is_not_usable():

    result = audit(
        make_discovery(),

        make_discovery(success=False),
    )

    assert not result.usable

    assert result.recall is None


def test_truncated_reference_is_not_usable():

    reference = make_discovery()

    reference.truncated = True

    result = audit(
        make_discovery(),

        reference,
    )

    assert not result.usable

    assert result.recall is None


def test_publication_date_conflict():

    candidate = make_discovery()

    reference = make_discovery()

    reference.articles[0].published_at = (
        NOW - timedelta(hours=2)
    )

    result = audit(
        candidate,

        reference,
    )

    assert result.recall == 1.0

    assert result.conflicting_dates == 1

    assert not result.passed


def test_candidate_extra_articles_are_counted():

    result = audit(
        make_discovery(range(110)),

        make_discovery(range(100)),
    )

    assert result.recall == 1.0

    assert result.extra_count == 10

    assert result.passed


def test_audit_statistics_are_persistent(tmp_path):

    profile = make_profile()

    result = audit(
        make_discovery(range(99)),

        make_discovery(range(100)),
    )

    updated = apply_coverage_audit(
        profile,

        result,
    )

    path = tmp_path / "brain.sqlite3"

    saved = BrainStore(path).save(
        updated,

        now=NOW,
    )

    loaded = BrainStore(path).load(ROOT)

    assert loaded == saved

    assert loaded.coverage_estimate == 0.99

    assert loaded.audit_window_hours == 24

    assert loaded.last_audit_at == NOW

    assert "/articles/" not in encode_profile(
        loaded
    )


def test_invalid_audit_preserves_previous_metrics():

    profile = replace(
        make_profile(),

        coverage_estimate=0.99,

        audit_window_hours=24,

        last_audit_at=NOW,
    )

    result = audit(
        make_discovery([]),

        make_discovery([]),
    )

    assert apply_coverage_audit(
        profile,

        result,
    ) == profile


def test_different_window_does_not_replace_audit():

    profile = make_profile()

    result = audit_coverage(
        make_discovery(),

        make_discovery(),

        checked_at=NOW,

        hours=48,
    )

    assert apply_coverage_audit(
        profile,

        result,
    ) == profile


def test_configurable_threshold(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_MIN_RECALL",
        "0.95",
    )

    config = CoverageConfig.from_env()

    assert config.min_recall == 0.95


def test_invalid_threshold():

    with pytest.raises(ValueError):

        CoverageConfig(
            min_recall=1.5,
        )
