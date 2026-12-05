import json

from dataclasses import replace

import pytest

from fats_news.brain.models import SiteProfile, SourcePlan
from fats_news.brain.store import (
    BrainStore,
    ProfileLimitExceeded,
    brain_limits,
    encode_profile,
    decode_profile,
)
from fats_news.core.models import SourceKind


ROOT = "https://example.com/"


def sample_source():
    return SourcePlan(
        url=ROOT + "news.xml",
        kind=SourceKind.NEWS_SITEMAP,
        parser_id="news_xml",
    )


def test_default_extended_limits(monkeypatch):

    monkeypatch.delenv(
        "FAST_NEWS_BRAIN_MAX_PROFILE_BYTES",
        raising=False,
    )

    monkeypatch.delenv(
        "FAST_NEWS_BRAIN_MAX_SOURCES",
        raising=False,
    )

    limits = brain_limits()

    assert limits["max_profile_bytes"] == 10485760

    assert limits["max_strategy_sources"] == 1024


def test_configurable_profile_limit(tmp_path, monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_BRAIN_MAX_PROFILE_BYTES",
        "128",
    )

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    with pytest.raises(ProfileLimitExceeded):
        brain.save(
            SiteProfile(
                site_url=ROOT,
                sources=(sample_source(),),
            )
        )


def test_configurable_source_limit(tmp_path, monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_BRAIN_MAX_SOURCES",
        "1",
    )

    first = sample_source()

    second = replace(
        first,
        url=ROOT + "another.xml",
    )

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    with pytest.raises(ProfileLimitExceeded):
        brain.save(
            SiteProfile(
                site_url=ROOT,
                sources=(first, second),
            )
        )


def test_extended_strategy_survives_restart(tmp_path):

    path = tmp_path / "brain.sqlite3"

    source = replace(
        sample_source(),
        parent_url=ROOT + "sitemap.xml",
        relation="sitemap_child",
        coverage_groups=("language:az", "category:news"),
        mean_overlap_ratio=0.25,
        pagination_mode="none",
    )

    saved = BrainStore(path).save(
        SiteProfile(
            site_url=ROOT,
            sources=(source,),
        )
    )

    loaded = BrainStore(path).load(ROOT)

    assert loaded == saved

    assert loaded.sources[0].parent_url == (
        ROOT + "sitemap.xml"
    )

    assert loaded.sources[0].coverage_groups == (
        "language:az",
        "category:news",
    )

    assert loaded.sources[0].mean_overlap_ratio == 0.25


def test_old_profile_remains_compatible():

    profile = SiteProfile(
        site_url=ROOT,
        sources=(sample_source(),),
    )

    payload = json.loads(
        encode_profile(profile)
    )

    source = payload["sources"][0]

    for key in (
        "parent_url",
        "relation",
        "coverage_groups",
        "mean_overlap_ratio",
        "pagination_mode",
    ):
        source.pop(key)

    restored = decode_profile(
        json.dumps(payload),
        revision=1,
    )

    assert restored.sources[0].coverage_groups == ()

    assert restored.sources[0].mean_overlap_ratio is None


def test_invalid_configuration(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_BRAIN_MAX_SOURCES",
        "0",
    )

    with pytest.raises(ValueError):
        brain_limits()
