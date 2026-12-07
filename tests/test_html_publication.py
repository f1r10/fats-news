from datetime import datetime, timezone

from fats_news.parsers.html_publication import (
    local_timestamp,
    resolve_publication,
    parse_listing_html,
)


ROOT = "https://example.com/"


def test_numeric_local_date():
    assert local_timestamp("2026.12.04, 23:35") == (
        datetime(2026, 12, 4, 23, 35)
    )


def test_russian_local_date():
    assert local_timestamp("4 декабря 2026 21:17") == (
        datetime(2026, 12, 4, 21, 17)
    )


def test_no_timezone_guess(monkeypatch):
    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES", raising=False
    )
    assert resolve_publication(
        "2026.12.04, 23:35", ROOT
    ) is None


def test_explicit_timezone_configuration(monkeypatch):
    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"Asia/Baku"}',
    )

    assert resolve_publication(
        "2026.12.04, 23:35", ROOT
    ) == datetime(
        2026, 12, 4, 19, 35,
        tzinfo=timezone.utc,
    )


def test_listing_cards_without_article_requests(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"UTC"}',
    )

    body = b"""
    <html><ul>
      <li class="article_item">
        <a href="/post/1">First published news title</a>
        <span class="date">2026.12.04, 23:35</span>
      </li>
      <li class="article_item">
        <a href="/post/2">Second published news title</a>
        <span class="date">2026.12.04, 22:35</span>
      </li>
    </ul></html>
    """

    articles = parse_listing_html(body, ROOT)

    assert len(articles) == 2
    assert all(a.published_at for a in articles)


def test_title_date_is_not_publication_date():

    body = b"""
    <html><ul>
      <li><a href="/post/1">News on 2026.12.04, 23:35</a></li>
      <li><a href="/post/2">News on 2026.12.04, 22:35</a></li>
    </ul></html>
    """

    assert parse_listing_html(body, ROOT) == []


def test_jalali_calendar_conversion():

    assert local_timestamp(
        "۱۴۰۵.۰۹.۱۳, ۲۳:۳۱",
        calendar="jalali",
    ) == datetime(2026, 12, 4, 23, 31)


def test_no_implicit_jalali_calendar():

    assert local_timestamp(
        "۱۴۰۵.۰۹.۱۳, ۲۳:۳۱"
    ) is None


def test_calendar_does_not_imply_timezone(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_SITE_CALENDARS",
        '{"example.com":"jalali"}',
    )

    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES",
        raising=False,
    )

    assert resolve_publication(
        "۱۴۰۵.۰۹.۱۳, ۲۳:۳۱",
        ROOT,
    ) is None


def test_configured_calendar_and_timezone(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_SITE_CALENDARS",
        '{"example.com":"jalali"}',
    )

    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"Asia/Tehran"}',
    )

    assert resolve_publication(
        "۱۴۰۵.۰۹.۱۳, ۲۳:۳۱",
        ROOT,
    ) == datetime(
        2026, 12, 4, 20, 1,
        tzinfo=timezone.utc,
    )


def test_nonstandard_jsonld_timestamp():

    assert local_timestamp(
        "2026-12-04 : 23:35:00"
    ) == datetime(2026, 12, 4, 23, 35)


def test_nonstandard_timestamp_without_timezone(monkeypatch):

    monkeypatch.delenv(
        "FAST_NEWS_SITE_TIMEZONES",
        raising=False,
    )

    assert resolve_publication(
        "2026-12-04 : 23:35:00",
        ROOT,
    ) is None


def test_nonstandard_timestamp_with_timezone(monkeypatch):

    monkeypatch.setenv(
        "FAST_NEWS_SITE_TIMEZONES",
        '{"example.com":"Asia/Baku"}',
    )

    assert resolve_publication(
        "2026-12-04 : 23:35:00",
        ROOT,
    ) == datetime(
        2026, 12, 4, 19, 35,
        tzinfo=timezone.utc,
    )


def test_invalid_nonstandard_timestamp():

    assert local_timestamp(
        "2026-12-04 : 29:75:00"
    ) is None


def test_arabic_named_month_and_naive_rfc_are_local_clocks(monkeypatch):
    from fats_news.parsers.html_publication import local_timestamp,resolve_publication
    from datetime import datetime,timezone
    assert local_timestamp("02:47 م الأحد 06 ديسمبر 2026")==datetime(2026,12,6,14,47)
    assert local_timestamp("Sun, 06 Dec 2026 14:47:00")==datetime(2026,12,6,14,47)
    monkeypatch.delenv("FAST_NEWS_SITE_TIMEZONES",raising=False)
    assert resolve_publication("02:47 م الأحد 06 ديسمبر 2026",ROOT) is None
    assert resolve_publication("Sun, 06 Dec 2026 14:47:00",ROOT) is None
    monkeypatch.setenv("FAST_NEWS_SITE_TIMEZONES",'{"example.com":"Africa/Cairo"}')
    expected=datetime(2026,12,6,12,47,tzinfo=timezone.utc)
    assert resolve_publication("02:47 م الأحد 06 ديسمبر 2026",ROOT)==expected
    assert resolve_publication("Sun, 06 Dec 2026 14:47:00",ROOT)==expected
    assert local_timestamp("02:47 م الأحد 31 فبراير 2026") is None
