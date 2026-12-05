from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fats_news.brain.models import (
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.brain.planner import (
    PlannerConfig,
    create_execution_plan,
    source_utility,
)

from fats_news.brain.store import BrainStore

from fats_news.core.models import (
    ScanMode,
    SourceKind,
)

from fats_news.parsers.registry import PARSER_VERSION


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def source(
    name,
    *,
    role=PlanRole.PRIMARY,
    kind=SourceKind.NEWS_SITEMAP,
    parser_id="news_xml",
    latency=100,
    unique=100,
):

    return SourcePlan(
        url=ROOT + name,
        role=role,
        kind=kind,
        parser_id=parser_id,
        parser_version=PARSER_VERSION,
        observations=5,
        success_rate=1.0,
        date_quality=1.0,
        mean_latency_ms=latency,
        mean_unique_yield=unique,
    )


def sample_profile():

    return SiteProfile(
        site_url=ROOT,
        learned_window_hours=24,
        scans=5,
        successful_scans=5,
        last_validated_at=NOW,

        sources=(

            source(
                "news-slow.xml",
                latency=500,
                unique=100,
            ),

            source(
                "news-fast.xml",
                latency=100,
                unique=150,
            ),

            source(
                "rss.xml",
                role=PlanRole.FALLBACK,
                kind=SourceKind.RSS,
                parser_id="rss",
                unique=0,
            ),

            source(
                "sitemap.xml",
                role=PlanRole.INVENTORY,
                kind=SourceKind.SITEMAP_INDEX,
                parser_id="sitemap_index",
                unique=0,
            ),

            *(
                source(
                    f"archive-{i}.xml",
                    role=PlanRole.EXPLORATION,
                    kind=SourceKind.URL_SITEMAP,
                    parser_id="url_sitemap",
                    unique=0,
                )
                for i in range(65)
            ),
        ),
    )


def test_unknown_site_requires_cold_discovery():

    plan = create_execution_plan(
        None,
        now=NOW,
    )

    assert plan.mode == ScanMode.COLD
    assert plan.requires_discovery
    assert not plan.primary_urls


def test_learned_site_uses_fast_path():

    plan = create_execution_plan(
        sample_profile(),
        now=NOW,
    )

    assert plan.mode == ScanMode.FAST

    assert not plan.requires_discovery

    assert len(plan.primary_urls) == 2

    assert len(plan.inventory_urls) == 1

    assert len(plan.fallback_urls) == 1

    assert not plan.exploration_urls

    assert not plan.run_fallback_immediately

    assert plan.initial_urls == (
        ROOT + "news-fast.xml",
        ROOT + "news-slow.xml",
    )


@pytest.mark.parametrize(
    "days",
    [1, 30, 120, 365],
)
def test_strategy_age_does_not_force_rediscovery(
    tmp_path,
    days,
):

    path = tmp_path / "brain.sqlite3"

    profile = sample_profile()

    BrainStore(path).save(
        profile,
        now=NOW,
    )

    loaded = BrainStore(path).load(ROOT)

    plan = create_execution_plan(
        loaded,
        now=NOW + timedelta(days=days),
    )

    assert plan.mode == ScanMode.FAST

    assert not plan.requires_discovery

    assert len(plan.primary_urls) == 2

    assert bool(plan.exploration_urls) == (days >= 30)
    assert plan.audit_recommended == (days >= 30)


def test_wider_time_window_activates_alternatives():

    plan = create_execution_plan(
        sample_profile(),
        hours=72,
        now=NOW,
    )

    assert plan.mode == ScanMode.FAST

    assert plan.run_fallback_immediately

    assert ROOT + "rss.xml" in plan.initial_urls

    assert len(plan.exploration_urls) == 3


def test_parser_version_change_triggers_recovery():

    profile = sample_profile()

    changed = replace(
        profile.sources[0],
        parser_version=PARSER_VERSION + 1,
    )

    profile = replace(
        profile,
        sources=(
            changed,
            *profile.sources[1:],
        ),
    )

    plan = create_execution_plan(
        profile,
        now=NOW,
    )

    assert plan.mode == ScanMode.RECOVERY

    assert plan.requires_discovery

    assert plan.run_fallback_immediately

    assert "parser_version_changed" in plan.reasons


def test_missing_primary_triggers_recovery():

    profile = sample_profile()

    profile = replace(
        profile,
        sources=tuple(
            source
            for source in profile.sources
            if source.role != PlanRole.PRIMARY
        ),
    )

    plan = create_execution_plan(
        profile,
        now=NOW,
    )

    assert plan.mode == ScanMode.RECOVERY

    assert plan.requires_discovery

    assert plan.run_fallback_immediately


def test_periodic_audit_is_bounded():

    profile = replace(
        sample_profile(),
        scans=20,
    )

    plan = create_execution_plan(
        profile,
        now=NOW,

        config=PlannerConfig(
            audit_interval_scans=20,
            max_exploration_sources=2,
        ),
    )

    assert plan.mode == ScanMode.FAST

    assert plan.audit_recommended

    assert len(plan.exploration_urls) == 2

    assert not plan.requires_discovery


def test_environment_configuration(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_AUDIT_INTERVAL_SCANS",
        "50",
    )

    monkeypatch.setenv(
        "FAST_NEWS_MAX_EXPLORATION_SOURCES",
        "7",
    )

    config = PlannerConfig.from_env()

    assert config.audit_interval_scans == 50

    assert config.max_exploration_sources == 7


def test_high_cost_reduces_source_utility():

    fast = source(
        "fast.xml",
        latency=100,
    )

    slow = source(
        "slow.xml",
        latency=1000,
    )

    assert source_utility(fast) > source_utility(slow)


def test_coverage_is_not_falsely_guaranteed():

    plan = create_execution_plan(
        sample_profile(),
        now=NOW,
    )

    assert plan.coverage_unverified


def test_all_primary_partitions_are_preserved():

    profile = sample_profile()

    plan = create_execution_plan(
        profile,
        now=NOW,

        config=PlannerConfig(
            max_exploration_sources=0,
        ),
    )

    assert set(plan.primary_urls) == {
        ROOT + "news-fast.xml",
        ROOT + "news-slow.xml",
    }
