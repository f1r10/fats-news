import sqlite3

import pytest

from contextlib import closing

from fats_news.brain.models import SiteProfile

from fats_news.brain.store import (
    BrainError,
    BrainStore,
)


ROOT = "https://example.com/"
WWW = "https://www.example.com/"
HTTP = "http://example.com/"


def test_existing_database_migration(tmp_path):

    path = tmp_path / "brain.sqlite3"

    brain = BrainStore(path)

    original = brain.save(
        SiteProfile(site_url=ROOT)
    )

    # Simulate an existing schema without alias memory.
    # This operation affects only the temporary test DB.

    with closing(sqlite3.connect(path)) as con:

        with con:

            con.execute("DROP TABLE site_aliases")

    restored = BrainStore(path)

    assert restored.load(ROOT) == original

    assert restored.get_alias(ROOT) is None

    assert restored.stats()["sites"] == 1


def test_alias_survives_restart(tmp_path):

    path = tmp_path / "brain.sqlite3"

    brain = BrainStore(path)

    saved = brain.save(
        SiteProfile(site_url=WWW)
    )

    brain.remember_alias(ROOT, WWW)

    restarted = BrainStore(path)

    assert restarted.get_alias(ROOT) == WWW

    assert restarted.load(ROOT) == saved

    assert restarted.load(WWW) == saved

    assert restarted.load(
        ROOT,
        resolve_alias=False,
    ) is None

    assert restarted.stats()["sites"] == 1


@pytest.mark.parametrize(
    "destination",
    [
        "https://external.example.net/",
        "http://example.com/",
        "https://www.example.com:8443/",
    ],
)
def test_unsafe_alias_is_rejected(
    tmp_path,
    destination,
):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    with pytest.raises(ValueError):

        brain.remember_alias(
            ROOT,
            destination,
        )


def test_alias_requires_existing_strategy(tmp_path):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    with pytest.raises(BrainError):

        brain.remember_alias(ROOT, WWW)

    assert brain.get_alias(ROOT) is None


def test_self_alias_is_not_persisted(tmp_path):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    brain.save(
        SiteProfile(site_url=ROOT)
    )

    brain.remember_alias(ROOT, ROOT)

    assert brain.get_alias(ROOT) is None

    assert brain.stats()["sites"] == 1


def test_alias_chain_is_invalidated_safely(tmp_path):

    brain = BrainStore(
        tmp_path / "brain.sqlite3"
    )

    original = brain.save(
        SiteProfile(site_url=ROOT)
    )

    canonical = brain.save(
        SiteProfile(site_url=WWW)
    )

    brain.remember_alias(HTTP, ROOT)

    assert brain.get_alias(HTTP) == ROOT

    brain.remember_alias(ROOT, WWW)

    assert brain.get_alias(HTTP) is None

    assert brain.get_alias(ROOT) == WWW

    assert brain.load(ROOT) == canonical

    assert brain.load(
        ROOT,
        resolve_alias=False,
    ) == original

    # No previous strategy was deleted.
    assert brain.stats()["sites"] == 2
