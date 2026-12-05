import re

from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime

from dateutil.parser import isoparse

from fats_news.core.models import Article, DateStatus


ISO_TIME_PATTERN = re.compile(
    r"[Tt ]\d{2}:\d{2}"
)


def parse_publication_date(
    value: str | datetime | None,
    *,
    default_timezone: tzinfo | None = None,
) -> datetime | None:
    """
    Parse an explicit publication timestamp.

    Never substitute modification time for publication time.
    Never guess the timezone of a naive timestamp.
    """

    if value is None:
        return None

    if isinstance(value, datetime):
        result = value

    elif isinstance(value, str):
        value = value.strip()

        if not value:
            return None

        result = None

        if ISO_TIME_PATTERN.search(value):
            try:
                result = isoparse(value)
            except (ValueError, TypeError, OverflowError):
                pass

        if result is None:
            try:
                result = parsedate_to_datetime(value)
            except (ValueError, TypeError, OverflowError):
                return None

    else:
        return None

    if result is None:
        return None

    if result.tzinfo is None or result.utcoffset() is None:
        if default_timezone is None:
            return None

        # A local clock reading within a DST transition can denote two
        # instants (or no instant). Without an offset, neither is proven.
        if (result.replace(tzinfo=default_timezone, fold=0).utcoffset()
            != result.replace(tzinfo=default_timezone, fold=1).utcoffset()):
            return None

        result = result.replace(tzinfo=default_timezone)

    try:
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def classify_articles(
    articles: list[Article],
    *,
    hours: int,
    now: datetime,
) -> list[Article]:
    """
    Recalculate article date status for the requested window.
    Input articles remain unchanged.
    """

    if hours <= 0:
        raise ValueError("Time window must be greater than zero")

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    checked_at = now.astimezone(timezone.utc)
    cutoff = checked_at - timedelta(hours=hours)

    results = []

    for article in articles:
        published = parse_publication_date(
            article.published_at
        )

        if article.metadata.get("publication_conflict"):
            published = None

        if published is None:
            status = DateStatus.UNKNOWN_DATE

        elif published > checked_at:
            status = DateStatus.FUTURE_DATE

        elif published < cutoff:
            status = DateStatus.OUT_OF_RANGE

        else:
            status = DateStatus.CONFIRMED

        results.append(
            replace(
                article,
                published_at=published,
                date_status=status,
            )
        )

    return results
