import json
import sqlite3

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fats_news.brain.models import (
    MAX_STRATEGY_SOURCES,
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.brain import store as store_module

from fats_news.brain.store import (
    BrainError,
    BrainStore,
    ProfileLimitExceeded,
    StrategyConflict,
    site_key,
)

from fats_news.core.models import SourceKind


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def sample_profile() -> SiteProfile:

    return SiteProfile(
        site_url=ROOT,

        sources=(
            SourcePlan(
                url=ROOT + "news.xml",
                kind=SourceKind.NEWS_SITEMAP,
                parser_id="news_xml",
                role=PlanRole.PRIMARY,
                priority=10,
                observations=1,
                success_rate=1.0,
                mean_latency_ms=150,
                mean_unique_yield=200,
                date_quality=1.0,
                observed_window_hours=24,
            ),

            SourcePlan(
                url=ROOT + "sitemap.xml",
                kind=SourceKind.SITEMAP_INDEX,
                parser_id="sitemap_index",
                role=PlanRole.INVENTORY,
            ),
        ),

        scans=1,

        successful_scans=1,

        confidence=0.8,

        mean_duration_ms=500,

        last_validated_at=NOW,
    )


def test_strategy_survives_restart(tmp_path):

    path = tmp_path / "brain.sqlite3"

    first = BrainStore(path)

    saved = first.save(
        sample_profile(),
        now=NOW,
    )

    second = BrainStore(path)

    loaded = second.load(ROOT)

    assert saved == loaded

    assert loaded.revision == 1

    assert loaded.primary_sources[0].parser_id == (
        "news_xml"
    )

    assert len(loaded.inventory_sources) == 1


@pytest.mark.parametrize("days", [30, 120, 365])
def test_strategy_has_no_expiration(
    tmp_path,
    days,
):

    path = tmp_path / "brain.sqlite3"

    old_date = NOW - timedelta(days=days)

    profile = replace(
        sample_profile(),
        last_validated_at=old_date,
    )

    BrainStore(path).save(
        profile,
        now=old_date,
    )

    loaded = BrainStore(path).load(ROOT)

    assert loaded is not None

    assert loaded.last_validated_at == old_date

    assert loaded.primary_sources[0].url == (
        ROOT + "news.xml"
    )


def test_repeated_updates_do_not_create_history(
    tmp_path,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    profile = brain.save(
        sample_profile(),
        now=NOW,
    )

    initial_bytes = brain.stats()[
        "profile_bytes"
    ]

    for index in range(100):

        profile = brain.save(
            replace(
                profile,
                scans=profile.scans + 1,
                successful_scans=(
                    profile.successful_scans + 1
                ),
            ),

            now=NOW + timedelta(minutes=index),
        )

    stats = brain.stats()

    assert stats["sites"] == 1

    assert profile.revision == 101

    assert profile.scans == 101

    # Only small integer fields changed.
    assert stats["profile_bytes"] < (
        initial_bytes + 128
    )


def test_concurrent_revision_conflict(tmp_path):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    original = brain.save(
        sample_profile(),
        now=NOW,
    )

    first = brain.load(ROOT)

    second = brain.load(ROOT)

    brain.save(
        replace(first, scans=2),
        now=NOW,
    )

    with pytest.raises(StrategyConflict):

        brain.save(
            replace(second, scans=3),
            now=NOW,
        )

    assert brain.load(ROOT).revision == 2

    assert original.revision == 1


def test_profile_source_limit(tmp_path):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    sources = tuple(
        SourcePlan(
            url=ROOT + f"feed-{index}.xml",
            kind=SourceKind.RSS,
            parser_id="rss",
        )
        for index in range(
            MAX_STRATEGY_SOURCES + 1
        )
    )

    with pytest.raises(ProfileLimitExceeded):

        brain.save(
            SiteProfile(
                site_url=ROOT,
                sources=sources,
            )
        )

    assert brain.load(ROOT) is None


def test_profile_byte_limit(
    tmp_path,
    monkeypatch,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    monkeypatch.setattr(
        store_module,
        "MAX_PROFILE_BYTES",
        64,
    )

    with pytest.raises(ProfileLimitExceeded):

        brain.save(sample_profile())

    assert brain.load(ROOT) is None


def test_cross_origin_source_is_rejected(
    tmp_path,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    source = SourcePlan(
        url="https://external.example/rss",
        kind=SourceKind.RSS,
        parser_id="rss",
    )

    with pytest.raises(ValueError):

        brain.save(
            SiteProfile(
                site_url=ROOT,
                sources=(source,),
            )
        )


def test_canonical_site_identity():

    assert site_key(
        "https://EXAMPLE.com:443/news"
    ) == ROOT

    assert site_key(
        "https://example.com/news?page=1"
    ) == ROOT

    assert site_key(
        "https://example.com:8443/news"
    ) == "https://example.com:8443/"

    assert site_key(
        "http://example.com/news"
    ) != ROOT


def test_profile_contains_no_article_history(
    tmp_path,
):

    path = tmp_path / "brain.sqlite3"

    brain = BrainStore(path)

    brain.save(
        sample_profile(),
        now=NOW,
    )

    with sqlite3.connect(path) as con:

        tables = con.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            """
        ).fetchall()

        raw = con.execute(
            """
            SELECT strategy_json
            FROM site_profiles
            """
        ).fetchone()[0]

    payload = json.loads(raw)

    assert set(tables) == {
        ("site_profiles",),
        ("site_aliases",),
    }

    assert "articles" not in payload

    assert "history" not in payload

    assert "html" not in payload

    assert "xml_body" not in payload

    assert len(payload["sources"]) == 2


def test_unknown_database_is_not_overwritten(
    tmp_path,
):

    path = tmp_path / "old.sqlite3"

    with sqlite3.connect(path) as con:

        con.execute(
            "CREATE TABLE legacy_data (value TEXT)"
        )

        con.execute(
            "INSERT INTO legacy_data VALUES ('keep')"
        )

    with pytest.raises(BrainError):

        BrainStore(path)

    with sqlite3.connect(path) as con:

        result = con.execute(
            "SELECT value FROM legacy_data"
        ).fetchone()[0]

    assert result == "keep"


def test_unaudited_coverage_is_rejected(
    tmp_path,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    profile = replace(
        sample_profile(),
        coverage_estimate=0.99,
    )

    with pytest.raises(ValueError):

        brain.save(profile)


def test_different_origins_are_isolated(
    tmp_path,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    brain.save(
        sample_profile(),
        now=NOW,
    )

    brain.save(
        SiteProfile(
            site_url="https://another.example/",
        ),

        now=NOW,
    )

    assert brain.stats()["sites"] == 2

    assert brain.load(ROOT) is not None

    assert brain.load(
        "https://unknown.example/"
    ) is None
