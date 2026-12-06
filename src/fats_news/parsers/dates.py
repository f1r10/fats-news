import re

from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime

from dateutil.parser import isoparse

from fats_news.core.models import Article, DateStatus


ISO_TIME_PATTERN = re.compile(
    r"[Tt ]\d{2}:\d{2}"
)


# Full, unambiguous publisher display timestamps; never infer missing day/year/time.
_DISPLAY_MONTHS = {
    name: i
    for names in (
        "yanvar fevral mart aprel may iyun iyul avqust sentyabr oktyabr noyabr dekabr",
        "января февраля марта апреля мая июня июля августа сентября октября ноября декабря",
        "ocak şubat mart nisan mayıs haziran temmuz ağustos eylül ekim kasım aralık",
    )
    for i, name in enumerate(names.split(), 1)
}
_CLOCK = r"(?P<h>[0-9]{1,2}):(?P<m>[0-9]{2})(?::(?P<s>[0-9]{2}))?"
_DMY = r"(?P<d>[0-9]{1,2})\.(?P<mon>[0-9]{1,2})\.(?P<y>(?:19|20)[0-9]{2})"
_DISPLAY = (
    re.compile(_DMY + r"[, ]+" + _CLOCK),
    re.compile(_CLOCK + r"[, ]+" + _DMY),
    re.compile(r"(?P<d>[0-9]{1,2}) (?P<name>[^\W\d_]+) (?P<y>(?:19|20)[0-9]{2})[, ]+" + _CLOCK),
)
_OFFSET = re.compile(r"(?:\s*\(UTC\s*(?P<wrapped>[+-][0-9]{2}:[0-9]{2})\)|\s+(?:UTC\s*)?(?P<plain>[+-][0-9]{2}:?[0-9]{2})|\s+Z)$", re.I)


# Complete timestamps observed on Arabic-language publisher article pages.
# No relative times, missing year/day or timezone inference.
_ARABIC_CLOCK = r"(?P<h>[0-9]{1,2}):(?P<m>[0-9]{2})(?::(?P<s>[0-9]{2}))?"
_ARABIC_DAY = r"(?P<d>[0-9]{1,2})\s*[-/]\s*(?P<mon>[0-9]{1,2})\s*[-/]\s*(?P<y>(?:19|20)[0-9]{2})"
_YEAR_DAY = r"(?P<y>(?:19|20)[0-9]{2})-(?P<mon>[0-9]{1,2})-(?P<d>[0-9]{1,2})"
_WEEKDAY = r"(?:السبت|الأحد|الاحد|الاثنين|الإثنين|الثلاثاء|الأربعاء|الاربعاء|الخميس|الجمعة|saturday|sunday|monday|tuesday|wednesday|thursday|friday)"
_ARABIC_DISPLAY = (
    re.compile(_ARABIC_DAY + r"[, ]+" + _ARABIC_CLOCK),
    re.compile(_ARABIC_CLOCK + r"[, ]+" + _ARABIC_DAY),
    re.compile(_ARABIC_CLOCK + r"\s*(?P<ampm>ص|م|am|pm)\s+" + _ARABIC_DAY),
    re.compile(r"(?:" + _WEEKDAY + r"\s*-\s*)?(?P<ampm>am|pm)\s+" + _ARABIC_CLOCK + r"\s*\|\s*" + _YEAR_DAY),
)


def parse_display_timestamp(value: str) -> datetime | None:
    if not isinstance(value, str) or len(value) > 160:
        return None
    text = " ".join(value.split()).lower().replace("i\u0307", "i")
    text = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    offset = _OFFSET.search(text)
    zone = None
    if offset:
        raw = offset.group("wrapped") or offset.group("plain")
        if raw is None:
            zone = timezone.utc
        else:
            digits = raw[1:].replace(":", "")
            h, m = int(digits[:2]), int(digits[2:])
            if h > 23 or m > 59:
                return None
            zone = timezone(timedelta(minutes=(h * 60 + m) * (-1 if raw[0] == "-" else 1)))
        text = text[:offset.start()].rstrip()
    for pattern in (*_DISPLAY, *_ARABIC_DISPLAY):
        match = pattern.fullmatch(text)
        if not match:
            continue
        g = match.groupdict()
        month = int(g["mon"]) if g.get("mon") else _DISPLAY_MONTHS.get(g.get("name"))
        if month is None:
            return None
        try:
            hour = int(g["h"])
            marker = g.get("ampm")
            if marker:
                if not 1 <= hour <= 12:
                    return None
                hour = hour % 12 + (12 if marker in ("pm", "م") else 0)
            return datetime(int(g["y"]), month, int(g["d"]), hour,
                            int(g["m"]), int(g.get("s") or 0), tzinfo=zone)
        except ValueError:
            return None
    return None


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
            result = parse_display_timestamp(value)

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


def second_precision_consensus(values):
    """Match a second-aligned value to one finer value in that same second.

    No rolling tolerance, rounding across a second, or reconciliation of
    different fractional values. Call only for explicit publication evidence.
    """
    stamps=set(values)
    if not stamps:
        return None
    if len(stamps)==1:
        return next(iter(stamps))
    if len(stamps)!=2:
        return None
    coarse,fine=sorted(stamps)
    if coarse.microsecond==0 and fine.microsecond and fine.replace(microsecond=0)==coarse:
        return fine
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
