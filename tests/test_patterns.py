import json

from datetime import datetime, timezone

from fats_news.brain.models import SiteProfile

from fats_news.brain.patterns import (
    make_pattern,
    learn_url_patterns,
    match_url_patterns,
    article_candidate_score,
)

from fats_news.brain.store import (
    BrainStore,
    encode_profile,
    decode_profile,
)

from fats_news.core.models import (
    Article,
    DateStatus,
)


ROOT = "https://example.com/"

NOW = datetime(
    2026, 12, 4,
    tzinfo=timezone.utc,
)


def profile():
    return SiteProfile(site_url=ROOT)


def articles(prefix, count=10):

    return [
        Article(
            url=ROOT + prefix + f"/article-{i}",
            published_at=NOW,
            date_status=DateStatus.CONFIRMED,
        )
        for i in range(count)
    ]


def test_category_pattern():

    assert make_pattern(
        ROOT + "politics/article-name", ROOT
    ) == ("=politics", ":slug")


def test_language_pattern():

    assert make_pattern(
        ROOT + "ru/politics/article-name", ROOT
    ) == ("=ru", "=politics", ":slug")


def test_numeric_pattern():

    assert make_pattern(
        ROOT + "news/123456", ROOT
    ) == ("=news", ":numeric_id")


def test_dated_archive_pattern():

    assert make_pattern(
        ROOT + "2026/12/04/article-name", ROOT
    ) == (
        ":year", ":month", ":day", ":slug"
    )


def test_learning_requires_multiple_articles():

    updated = learn_url_patterns(
        profile(), articles("politics", 2)
    )

    assert not updated.url_patterns


def test_duplicate_articles_do_not_create_support():

    updated = learn_url_patterns(
        profile(), articles("politics", 1) * 100
    )

    assert not updated.url_patterns


def test_unconfirmed_articles_are_not_learned():

    sample = articles("politics")

    for article in sample:
        article.date_status = DateStatus.UNKNOWN_DATE

    assert not learn_url_patterns(
        profile(), sample
    ).url_patterns


def test_cross_origin_is_rejected():

    assert make_pattern(
        "https://another.example/news/article", ROOT
    ) is None


def test_candidate_ranking():

    updated = learn_url_patterns(
        profile(), articles("politics")
    )

    assert article_candidate_score(
        updated, ROOT + "politics/new-article"
    ) > 0

    assert article_candidate_score(
        updated, ROOT + "contact"
    ) == 0


def test_patterns_survive_restart(tmp_path):

    updated = learn_url_patterns(
        profile(), articles("politics")
    )

    path = tmp_path / "brain.sqlite3"

    saved = BrainStore(path).save(updated)

    loaded = BrainStore(path).load(ROOT)

    assert loaded == saved

    assert loaded.url_patterns[0].template == (
        "/politics/{slug}"
    )

    assert "article-1" not in encode_profile(loaded)


def test_learning_preserves_unobserved_patterns():

    first = learn_url_patterns(
        profile(), articles("politics")
    )

    second = learn_url_patterns(
        first, articles("sports")
    )

    assert len(second.url_patterns) == 2


def test_learning_updates_aggregate_statistics():

    first = learn_url_patterns(
        profile(), articles("politics")
    )

    second = learn_url_patterns(
        first, articles("politics", 20)
    )

    assert len(second.url_patterns) == 1
    assert second.url_patterns[0].observations == 2
    assert second.url_patterns[0].support == 20


def test_different_languages_remain_separate():

    updated = learn_url_patterns(
        profile(),
        articles("politics") + articles("ru/politics"),
    )

    assert len(updated.url_patterns) == 2

    matches = match_url_patterns(
        updated, ROOT + "ru/politics/new-article"
    )

    assert len(matches) == 1

    assert matches[0].template == (
        "/ru/politics/{slug}"
    )


def test_non_article_file_is_not_learned():

    assert make_pattern(
        ROOT + "images/photo.jpg", ROOT
    ) is None


def test_legacy_profile_remains_compatible():

    payload = json.loads(
        encode_profile(profile())
    )

    payload.pop("url_patterns")

    restored = decode_profile(
        json.dumps(payload),
        revision=1,
    )

    assert restored.url_patterns == ()
    assert restored.revision == 1
