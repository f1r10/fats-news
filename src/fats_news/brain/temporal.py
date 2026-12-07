import math
import os

from collections import defaultdict
from datetime import datetime, timedelta

from fats_news.brain.models import SiteProfile
from fats_news.discovery.sources import SourceDiscovery
from fats_news.parsers.dates import parse_publication_date


def boundary_tolerance(hours: int) -> float:

    configured = float(
        os.getenv(
            "FAST_NEWS_TEMPORAL_TOLERANCE_HOURS",
            "1.0",
        )
    )

    if not math.isfinite(configured) or configured < 0:
        raise ValueError("Invalid temporal tolerance")

    if hours <= 0:
        raise ValueError("Invalid time window")

    # Maximum 2% of the requested window.
    return min(configured, hours * 0.02)


def horizon_supports(
    horizon: float,
    hours: int,
) -> bool:

    return (
        math.isfinite(horizon)
        and horizon > 0
        and horizon >= hours - boundary_tolerance(hours)
    )


def learned_horizon_supports(
    profile: SiteProfile,
    hours: int,
) -> bool:
    """
    Evaluate historical evidence for planning.

    Historical horizon is not a coverage guarantee.
    """

    if not profile.primary_sources:
        return False

    return all(
        horizon_supports(
            source.observed_window_hours,
            hours,
        )
        for source in profile.primary_sources
    )


def live_horizon_supports(
    profile: SiteProfile,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int,
) -> bool:
    """
    Validate the current temporal horizon independently
    for every learned primary source.

    No historical article data is required.
    """

    if discovery.truncated:
        return False

    if not profile.primary_sources:
        return False

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError("Scan time must be timezone-aware")

    observations = {
        item.url: item
        for item in discovery.observations
    }

    aliases = {
        item.final_url: item.url
        for item in observations.values()
        if item.final_url
    }

    def resolve(url):

        if url in observations:
            return url

        return aliases.get(url, url)

    pagination = defaultdict(set)

    for edge in discovery.edges:

        if edge.relation == "pagination":

            pagination[resolve(edge.parent_url)].add(
                resolve(edge.child_url)
            )

    cutoff = checked_at - timedelta(hours=hours)

    for source in profile.primary_sources:

        dates = []

        pending = [source.url]

        visited = set()

        while pending:

            url = pending.pop()

            if url in visited:
                continue

            visited.add(url)

            observation = observations.get(url)

            if observation is None or not observation.success:
                return False

            for article in discovery.source_articles.get(
                url, ()
            ):

                published = parse_publication_date(
                    article.published_at
                )

                if (
                    published is not None
                    and published <= checked_at
                ):
                    dates.append(published)

            pending.extend(
                pagination.get(url, ())
            )

        if not dates:
            return False

        if not any(date >= cutoff for date in dates):
            return False

        horizon = (
            checked_at - min(dates)
        ).total_seconds() / 3600

        if not horizon_supports(horizon, hours):
            return False

    return True


def observed_window_support(discovery, checked_at, hours):
    """Conservative date-envelope evidence for a bounded observed snapshot.

    Unlike the activation gate, this can describe a quiet source. Require
    fully dated successful publication leaves and an observed span at least
    as long as the requested interval if there are no recent rows. A short
    stale snapshot, an empty feed, or an undated archive cannot certify quiet.
    """
    from fats_news.core.models import SourceKind
    if discovery.truncated or discovery.pagination_incomplete or discovery.errors:
        return False
    leaves=[]
    for obs in discovery.observations:
        if not obs.success:
            return False
        if obs.kind==SourceKind.SITEMAP_INDEX:
            continue
        # The ordinary engine may additionally inspect a navigation-only
        # homepage after an empty structured result. A successful homepage
        # with no candidate links/items adds no publication evidence.
        from urllib.parse import urlsplit
        if (obs.kind==SourceKind.HTML_LISTING and not obs.items_found
                and not obs.articles_found and urlsplit(obs.url).path in ("","/")):
            continue
        if obs.kind not in (SourceKind.RSS,SourceKind.ATOM,SourceKind.NEWS_SITEMAP,SourceKind.JSON_API):
            return False
        rows=discovery.source_articles.get(obs.url,())
        if not rows or any(a.published_at is None or a.published_at>checked_at
                           or a.metadata.get("publication_conflict") for a in rows):
            return False
        dates=[a.published_at for a in rows]
        cutoff=checked_at-timedelta(hours=hours)
        if min(dates)>cutoff:
            return False
        if max(dates)<cutoff and (max(dates)-min(dates)).total_seconds()<hours*3600:
            return False
        leaves.append(obs)
    return bool(leaves)
