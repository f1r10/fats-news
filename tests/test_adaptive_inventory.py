from dataclasses import replace
from datetime import datetime, timedelta, timezone

from fats_news.brain.models import (
    SiteProfile,
    SourcePlan,
    PlanRole,
)
from fats_news.brain.planner import create_execution_plan
from fats_news.core.models import SourceKind


ROOT = "https://example.com/"


def make_profile(scans=1, inventory_count=6):

    primary = SourcePlan(
        url=ROOT + "news.xml",
        kind=SourceKind.NEWS_SITEMAP,
        parser_id="news_xml",
        role=PlanRole.PRIMARY,
        observed_window_hours=48,
    )

    inventory = tuple(
        SourcePlan(
            url=ROOT + f"index-{i}.xml",
            kind=SourceKind.SITEMAP_INDEX,
            parser_id="sitemap_index",
            role=PlanRole.INVENTORY,
        )
        for i in range(inventory_count)
    )

    return SiteProfile(
        site_url=ROOT,
        sources=(primary,) + inventory,
        scans=scans,
        learned_window_hours=24,
    )


def test_normal_fast_defers_large_inventory(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_INVENTORY_INTERVAL_SCANS", "5"
    )

    plan = create_execution_plan(make_profile())

    assert len(plan.primary) == 1
    assert not plan.inventory
    assert "inventory_check_deferred" in plan.reasons


def test_periodic_inventory(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_INVENTORY_INTERVAL_SCANS", "5"
    )

    plan = create_execution_plan(
        make_profile(scans=5)
    )

    assert len(plan.inventory) == 6


def test_small_inventory_preserved():

    plan = create_execution_plan(
        make_profile(inventory_count=1)
    )

    assert len(plan.inventory) == 1


def test_long_idle_recommends_audit_without_scan_count_change():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    profile = replace(make_profile(), last_validated_at=now - timedelta(days=31))
    plan = create_execution_plan(profile, now=now)
    assert plan.audit_recommended
    assert len(plan.inventory) == 6


def test_audit_and_wider_window_preserve_inventory():

    profile = make_profile()

    audit = create_execution_plan(
        profile, force_audit=True
    )

    wider = create_execution_plan(
        profile, hours=48
    )

    assert len(audit.inventory) == 6
    assert len(wider.inventory) == 6
