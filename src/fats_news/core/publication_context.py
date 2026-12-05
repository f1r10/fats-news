import json
import os

from contextvars import ContextVar
from functools import wraps
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_context = ContextVar(
    "publication_context",
    default=None,
)


def validate_publication_settings(zone, calendar):

    if zone is not None:

        if (
            not isinstance(zone, str)
            or not zone
            or len(zone) > 128
        ):
            raise ValueError("Invalid publication timezone")

        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"Unknown publication timezone: {zone}"
            ) from exc

    if calendar not in (None, "gregorian", "jalali"):
        raise ValueError("Invalid publication calendar")


def read_mapping(name):

    data = json.loads(os.getenv(name, "{}"))

    if not isinstance(data, dict):
        raise ValueError(f"{name} must be a JSON object")

    return data


def select_publication_settings(
    canonical_url,
    requested_url=None,
    *,
    saved_zone=None,
    saved_calendar=None,
):

    hostname = urlsplit(canonical_url).hostname

    alias = (
        urlsplit(requested_url).hostname
        if requested_url
        else hostname
    )

    zones = read_mapping("FAST_NEWS_SITE_TIMEZONES")

    calendars = read_mapping("FAST_NEWS_SITE_CALENDARS")

    zone = zones.get(
        hostname,
        zones.get(alias, saved_zone),
    )

    calendar = calendars.get(
        hostname,
        calendars.get(alias, saved_calendar),
    )

    validate_publication_settings(zone, calendar)

    return zone, calendar


def bind_publication(url, zone, calendar):

    validate_publication_settings(zone, calendar)

    _context.set((
        urlsplit(url).hostname,
        zone,
        calendar,
    ))


def publication_settings(url):

    active = _context.get()

    if active is None:
        return select_publication_settings(url)

    hostname, zone, calendar = active

    if hostname != urlsplit(url).hostname:
        return None, None

    return zone, calendar


def isolated_publication_scan(function):

    @wraps(function)
    async def wrapped(*args, **kwargs):

        token = _context.set(None)

        try:
            return await function(*args, **kwargs)
        finally:
            _context.reset(token)

    return wrapped
