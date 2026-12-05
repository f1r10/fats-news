from dataclasses import replace

import pytest

from fats_news.brain.models import (
    SiteProfile,
    SourcePlan,
)

from fats_news.brain.planner import create_execution_plan

from fats_news.brain.temporal import (
    horizon_supports,
    learned_horizon_supports,
)

from fats_news.core.models import (
    ScanMode,
    SourceKind,
)


ROOT = "https://example.com/"


def profile():

    return SiteProfile(
        site_url=ROOT,
        learned_window_hours=24,
        scans=3,

        sources=(
            SourcePlan(
                url=ROOT + "az.xml",
                kind=SourceKind.NEWS_SITEMAP,
                parser_id="news_xml",
                observed_window_hours=47.52,
            ),

            SourcePlan(
                url=ROOT + "ru.xml",
                kind=SourceKind.NEWS_SITEMAP,
                parser_id="news_xml",
                observed_window_hours=55.97,
            ),
        ),
    )


def test_48_hour_horizon():

    assert learned_horizon_supports(
        profile(), 48
    )


def test_72_hour_horizon_is_insufficient():

    assert not learned_horizon_supports(
        profile(), 72
    )


def test_every_primary_partition_is_required():

    current = profile()

    changed = replace(
        current.sources[0],
        observed_window_hours=12,
    )

    current = replace(
        current,
        sources=(changed, current.sources[1]),
    )

    assert not learned_horizon_supports(
        current, 48
    )


def test_strict_temporal_boundary(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_TEMPORAL_TOLERANCE_HOURS",
        "0",
    )

    assert not horizon_supports(47.52, 48)

    assert horizon_supports(48, 48)


def test_48_hour_plan_reuses_strategy():

    plan = create_execution_plan(
        profile(),
        hours=48,
    )

    assert plan.mode == ScanMode.FAST

    assert not plan.requires_discovery

    assert not plan.run_fallback_immediately

    assert (
        "learned_temporal_horizon_supports_window"
        in plan.reasons
    )


def test_invalid_tolerance(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_TEMPORAL_TOLERANCE_HOURS",
        "-1",
    )

    with pytest.raises(ValueError):

        horizon_supports(48, 48)
