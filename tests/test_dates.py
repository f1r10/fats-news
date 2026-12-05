from datetime import datetime, timedelta, timezone

import pytest

from fats_news.core.models import Article, DateStatus
from fats_news.parsers.dates import (
    parse_publication_date,
    classify_articles,
)


NOW = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def test_iso_date():
    result = parse_publication_date(
        "2026-12-04T16:00:00+04:00"
    )

    assert result == NOW


def test_rss_date():
    result = parse_publication_date(
        "Fri, 04 Dec 2026 12:00:00 GMT"
    )

    assert result == NOW


def test_invalid_date():
    assert parse_publication_date("invalid") is None
    assert parse_publication_date("") is None
    assert parse_publication_date(None) is None


def test_naive_date_is_not_guessed():
    assert parse_publication_date(
        "2026-12-04T12:00:00"
    ) is None


def test_date_without_time():
    assert parse_publication_date(
        "2026-12-04"
    ) is None


def test_confirmed_date():
    articles = [
        Article(
            url="https://example.com/news/1",
            published_at=NOW - timedelta(hours=2),
        )
    ]

    result = classify_articles(
        articles,
        hours=24,
        now=NOW,
    )

    assert result[0].date_status == DateStatus.CONFIRMED


def test_unknown_date():
    result = classify_articles(
        [Article(url="https://example.com/news/1")],
        hours=24,
        now=NOW,
    )

    assert result[0].date_status == DateStatus.UNKNOWN_DATE


def test_out_of_range():
    result = classify_articles(
        [
            Article(
                url="https://example.com/news/1",
                published_at=NOW - timedelta(hours=25),
            )
        ],
        hours=24,
        now=NOW,
    )

    assert result[0].date_status == DateStatus.OUT_OF_RANGE


def test_future_date():
    result = classify_articles(
        [
            Article(
                url="https://example.com/news/1",
                published_at=NOW + timedelta(minutes=1),
            )
        ],
        hours=24,
        now=NOW,
    )

    assert result[0].date_status == DateStatus.FUTURE_DATE


def test_time_window_boundary():
    result = classify_articles(
        [
            Article(
                url="https://example.com/news/1",
                published_at=NOW - timedelta(hours=24),
            )
        ],
        hours=24,
        now=NOW,
    )

    assert result[0].date_status == DateStatus.CONFIRMED


def test_window_is_recalculated():
    article = Article(
        url="https://example.com/news/1",
        published_at=NOW - timedelta(hours=30),
    )

    first = classify_articles(
        [article],
        hours=24,
        now=NOW,
    )

    second = classify_articles(
        [article],
        hours=48,
        now=NOW,
    )

    assert first[0].date_status == DateStatus.OUT_OF_RANGE
    assert second[0].date_status == DateStatus.CONFIRMED

    assert article.date_status == DateStatus.UNKNOWN_DATE


def test_invalid_window():
    with pytest.raises(ValueError):
        classify_articles([], hours=0, now=NOW)


def test_naive_scan_time():
    with pytest.raises(ValueError):
        classify_articles(
            [],
            hours=24,
            now=datetime(2026, 12, 4),
        )
