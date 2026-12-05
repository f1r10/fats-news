from dataclasses import replace
from datetime import datetime, timedelta, timezone

from fats_news.brain.compiler import compile_strategy

from fats_news.brain.models import PlanRole

from fats_news.brain.recovery import recover_strategy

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
)


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def make_source(
    name,
    numbers,
    *,
    success=True,
    kind=SourceKind.NEWS_SITEMAP,
    parser_id="news_xml",
    signature="news:v1",
    latency=100,
    now=NOW,
    dated=True,
):

    url = ROOT + name

    articles = [
        Article(
            url=ROOT + f"articles/{number}",

            published_at=(
                now - timedelta(hours=1)
                if dated
                else None
            ),
        )
        for number in numbers
    ]

    observation = SourceObservation(
        url=url,

        final_url=url,

        success=success,

        kind=kind,

        parser_id=parser_id,

        parser_version=1,

        structure_signature=signature,

        duration_ms=latency,

        articles_found=len(articles),
    )

    return observation, articles


def discovery(*sources):

    return SourceDiscovery(
        articles=[
            article

            for _, articles in sources

            for article in articles
        ],

        observations=[
            observation
            for observation, _ in sources
        ],

        source_articles={
            observation.url: articles

            for observation, articles in sources
        },
    )


def initial_profile():

    return compile_strategy(
        ROOT,

        discovery(
            make_source(
                "az.xml",
                range(10),
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),

        checked_at=NOW,

        hours=24,

        duration_ms=500,
    )


def find_source(profile, name):

    return next(
        source

        for source in profile.sources

        if source.url == ROOT + name
    )


def recover(profile, result, *, now=NOW, hours=24):

    return recover_strategy(
        profile,

        result,

        checked_at=now,

        hours=hours,

        duration_ms=200,
    )


def test_healthy_strategy_is_preserved():

    previous = initial_profile()

    result = recover(
        previous,

        discovery(
            make_source(
                "az.xml",
                range(10),
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    assert result.resolved

    assert not result.recovered_urls

    assert not result.unresolved_urls

    assert len(result.profile.primary_sources) == 2


def test_structure_change_is_repaired():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
                signature="news:v2",
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.structure_signature == "news:v2"

    assert source.consecutive_failures == 0

    assert ROOT + "az.xml" in result.recovered_urls

    assert result.resolved


def test_parser_type_change_is_repaired():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),

                kind=SourceKind.RSS,

                parser_id="rss",

                signature="rss:v1",
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.kind == SourceKind.RSS

    assert source.parser_id == "rss"

    assert source.role == PlanRole.PRIMARY

    assert result.resolved


def test_failed_source_is_not_deleted():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                [],
                success=False,
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.role == PlanRole.PRIMARY

    assert source.parser_id == "news_xml"

    assert source.consecutive_failures == 1

    assert ROOT + "az.xml" in result.unresolved_urls

    assert not result.resolved


def test_new_alternative_is_activated():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                [],
                success=False,
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),

            make_source(
                "replacement.xml",
                range(10),
            ),
        ),
    )

    replacement = find_source(
        result.profile,
        "replacement.xml",
    )

    assert replacement.role == PlanRole.PRIMARY

    assert ROOT + "replacement.xml" in result.promoted_urls

    # The old source remains unresolved until audited.
    assert ROOT + "az.xml" in result.unresolved_urls


def test_invalid_replacement_is_rejected():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
                signature="news:v2",
                dated=False,
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.structure_signature == "news:v1"

    assert ROOT + "az.xml" in result.unresolved_urls

    assert ROOT + "az.xml" not in result.recovered_urls


def test_truncated_recovery_does_not_replace_parser():

    current = discovery(
        make_source(
            "az.xml",
            range(10),
            signature="news:v2",
        ),

        make_source(
            "ru.xml",
            range(10, 20),
        ),
    )

    current.truncated = True

    result = recover(
        initial_profile(),
        current,
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.structure_signature == "news:v1"

    assert not result.resolved

    assert "recovery_evidence_truncated" in result.reasons


def test_old_audit_is_invalidated_after_structure_change():

    profile = replace(
        initial_profile(),

        coverage_estimate=1.0,

        audit_window_hours=24,

        last_audit_at=NOW,

        confidence=0.9,
    )

    result = recover(
        profile,

        discovery(
            make_source(
                "az.xml",
                range(10),
                signature="news:v2",
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    assert result.profile.coverage_estimate is None

    assert result.profile.last_audit_at is None

    assert result.profile.confidence == 0.0


def test_different_window_does_not_replace_strategy():

    result = recover(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
                signature="news:v2",
            ),
        ),

        hours=72,
    )

    source = find_source(
        result.profile,
        "az.xml",
    )

    assert source.structure_signature == "news:v1"

    assert "recovery_window_mismatch" in result.reasons


def test_self_healing_after_120_days(tmp_path):

    path = tmp_path / "brain.sqlite3"

    brain = BrainStore(path)

    brain.save(
        initial_profile(),
        now=NOW,
    )

    later = NOW + timedelta(days=120)

    restarted = BrainStore(path)

    previous = restarted.load(ROOT)

    result = recover(
        previous,

        discovery(
            make_source(
                "az.xml",
                range(100, 110),
                signature="news:v2",
                now=later,
            ),

            make_source(
                "ru.xml",
                range(110, 120),
                now=later,
            ),
        ),

        now=later,
    )

    saved = restarted.save(
        result.profile,
        now=later,
    )

    assert saved.scans == 2

    assert saved.last_validated_at == later

    assert saved.revision == 2

    assert find_source(
        saved,
        "az.xml",
    ).structure_signature == "news:v2"

    assert BrainStore(path).load(ROOT) == saved

    assert "/articles/" not in encode_profile(saved)
