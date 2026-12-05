from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fats_news.brain.compiler import compile_strategy

from fats_news.brain.learner import (
    LearningConfig,
    ewma,
    learn_strategy,
)

from fats_news.brain.models import PlanRole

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
    latency=100,
    success=True,
    signature="news:v1",
    now=NOW,
):

    url = ROOT + name

    articles = [
        Article(
            url=ROOT + f"articles/{number}",
            published_at=now - timedelta(hours=1),
        )
        for number in numbers
    ]

    observation = SourceObservation(
        url=url,
        final_url=url,
        success=success,
        kind=SourceKind.NEWS_SITEMAP,
        parser_id="news_xml",
        parser_version=1,
        structure_signature=signature,
        duration_ms=latency,
        articles_found=len(articles),
    )

    return observation, articles


def discovery(*sources):

    return SourceDiscovery(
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


def learn(
    profile,
    result,
    *,
    now=NOW,
    hours=24,
):

    return learn_strategy(
        profile,
        ROOT,
        result,
        checked_at=now,
        hours=hours,
        duration_ms=200,
        config=LearningConfig(alpha=0.25),
    )


def find_source(profile, name):

    return next(
        source
        for source in profile.sources
        if source.url == ROOT + name
    )


def test_ewma():

    assert ewma(100, 20, 0.25) == 80


def test_invalid_learning_configuration():

    with pytest.raises(ValueError):
        LearningConfig(alpha=0)


def test_first_scan_compiles_strategy():

    profile = learn(
        None,

        discovery(
            make_source(
                "news.xml",
                range(10),
            ),
        ),
    )

    assert profile.scans == 1

    assert len(profile.primary_sources) == 1


def test_latency_learning():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
                latency=20,
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),
        ),
    )

    source = find_source(profile, "az.xml")

    assert source.mean_latency_ms == 80

    assert source.observations == 2

    assert profile.scans == 2


def test_unexecuted_source_is_unchanged():

    previous = initial_profile()

    profile = learn(
        previous,

        discovery(
            make_source(
                "az.xml",
                range(10),
            ),
        ),
    )

    assert find_source(
        previous, "ru.xml"
    ) == find_source(
        profile, "ru.xml"
    )


def test_failure_does_not_erase_strategy():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                [],
                success=False,
            ),
        ),
    )

    source = find_source(profile, "az.xml")

    assert source.role == PlanRole.PRIMARY

    assert source.success_rate == 0.75

    assert source.consecutive_failures == 1

    assert source.mean_unique_yield == 10

    assert source.parser_id == "news_xml"


def test_recovery_resets_failure_streak():

    failed = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                [],
                success=False,
            ),
        ),
    )

    recovered = learn(
        failed,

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

    source = find_source(recovered, "az.xml")

    assert source.consecutive_failures == 0

    assert source.success_rate > 0.75


def test_structure_change_preserves_previous_parser():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
                signature="news:v2",
            ),
        ),
    )

    source = find_source(profile, "az.xml")

    assert source.structure_signature == "news:v1"

    assert source.structure_mismatches == 1

    assert source.consecutive_failures == 1


def test_different_window_does_not_corrupt_yield():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(100),
            ),

            make_source(
                "ru.xml",
                range(100, 200),
            ),
        ),

        hours=72,
    )

    source = find_source(profile, "az.xml")

    assert source.mean_unique_yield == 10

    assert profile.learned_window_hours == 24


def test_complementary_new_source_is_learned():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),

            make_source(
                "extra.xml",
                range(20, 30),
            ),
        ),
    )

    source = find_source(
        profile,
        "extra.xml",
    )

    assert source.role == PlanRole.PRIMARY

    assert source.mean_unique_yield == 10

    assert len(profile.primary_sources) == 3


def test_redundant_new_source_is_fallback():

    profile = learn(
        initial_profile(),

        discovery(
            make_source(
                "az.xml",
                range(10),
            ),

            make_source(
                "ru.xml",
                range(10, 20),
            ),

            make_source(
                "duplicate.xml",
                range(10),
            ),
        ),
    )

    source = find_source(
        profile,
        "duplicate.xml",
    )

    assert source.role == PlanRole.FALLBACK

    assert source.mean_unique_yield == 0

    assert source.mean_overlap_ratio == 1.0


def test_truncated_scan_preserves_yield():

    result = discovery(
        make_source(
            "az.xml",
            range(100),
        ),

        make_source(
            "ru.xml",
            range(100, 200),
        ),
    )

    result.truncated = True

    profile = learn(
        initial_profile(),
        result,
    )

    assert find_source(
        profile, "az.xml"
    ).mean_unique_yield == 10


def test_learning_after_120_days(tmp_path):

    path = tmp_path / "brain.sqlite3"

    brain = BrainStore(path)

    brain.save(
        initial_profile(),
        now=NOW,
    )

    later = NOW + timedelta(days=120)

    restarted = BrainStore(path)

    previous = restarted.load(ROOT)

    profile = learn(
        previous,

        discovery(
            make_source(
                "az.xml",
                range(1000, 1010),
                now=later,
            ),

            make_source(
                "ru.xml",
                range(1010, 1020),
                now=later,
            ),
        ),

        now=later,
    )

    saved = restarted.save(
        profile,
        now=later,
    )

    assert saved.scans == 2

    assert saved.last_validated_at == later

    assert len(saved.primary_sources) == 2

    assert BrainStore(path).load(ROOT) == saved


def test_learning_memory_does_not_store_articles():

    profile = initial_profile()

    initial_size = len(
        encode_profile(profile).encode()
    )

    for index in range(100):

        offset = index * 100

        profile = learn(
            profile,

            discovery(
                make_source(
                    "az.xml",
                    range(offset, offset + 10),
                ),

                make_source(
                    "ru.xml",
                    range(offset + 10, offset + 20),
                ),
            ),
        )

    payload = encode_profile(profile)

    assert profile.scans == 101

    assert len(profile.sources) == 2

    assert "/articles/" not in payload

    assert len(payload.encode()) < initial_size + 512
