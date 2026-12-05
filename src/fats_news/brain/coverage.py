import math
import os

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from fats_news.brain.models import SiteProfile
from fats_news.discovery.sources import SourceDiscovery
from fats_news.parsers.dates import parse_publication_date


@dataclass(slots=True, frozen=True)
class CoverageConfig:

    min_recall: float = 0.99

    min_date_quality: float = 0.90

    def __post_init__(self):

        for value in (
            self.min_recall,
            self.min_date_quality,
        ):

            if not math.isfinite(value) or not 0 < value <= 1:

                raise ValueError(
                    "Invalid coverage threshold"
                )

    @classmethod
    def from_env(cls):

        return cls(
            min_recall=float(
                os.getenv(
                    "FAST_NEWS_MIN_RECALL",
                    "0.99",
                )
            ),

            min_date_quality=float(
                os.getenv(
                    "FAST_NEWS_MIN_DATE_QUALITY",
                    "0.90",
                )
            ),
        )


@dataclass(slots=True, frozen=True)
class ValidationResult:

    valid: bool

    requires_recovery: bool

    reasons: tuple[str, ...] = ()

    failed_sources: tuple[str, ...] = ()

    missing_sources: tuple[str, ...] = ()

    changed_sources: tuple[str, ...] = ()

    confirmed_articles: int = 0

    date_quality: float = 0.0


@dataclass(slots=True, frozen=True)
class CoverageAudit:

    checked_at: datetime

    hours: int

    usable: bool

    passed: bool

    reference_count: int

    candidate_count: int

    matched_count: int

    missing_count: int

    extra_count: int

    conflicting_dates: int

    recall: float | None

    reasons: tuple[str, ...] = ()


def validate_window(
    checked_at: datetime,
    hours: int,
) -> datetime:

    if hours <= 0:
        raise ValueError("Invalid time window")

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError(
            "Scan timestamp must be timezone-aware"
        )

    return checked_at.astimezone(
        timezone.utc
    )


def publication_map(
    articles,
) -> dict[str, set[datetime]]:

    result = defaultdict(set)

    for article in articles:

        published = parse_publication_date(
            article.published_at
        )

        if published is not None:

            result[article.url].add(
                published
            )

    return dict(result)


def recent_urls(
    articles,
    *,
    checked_at: datetime,
    hours: int,
) -> set[str]:

    checked_at = validate_window(
        checked_at,
        hours,
    )

    cutoff = checked_at - timedelta(
        hours=hours
    )

    return {
        url

        for url, dates in
        publication_map(articles).items()

        if any(
            cutoff <= date <= checked_at
            for date in dates
        )
    }


def validate_execution(
    profile: SiteProfile,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int = 24,
    config: CoverageConfig | None = None,
) -> ValidationResult:
    """
    Validate live execution against learned strategy.

    Successful validation is a health check,
    not proof of complete website coverage.
    """

    config = config or CoverageConfig.from_env()

    checked_at = validate_window(
        checked_at,
        hours,
    )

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

            pagination[
                resolve(edge.parent_url)
            ].add(
                resolve(edge.child_url)
            )

    reasons = []
    failed = set()
    missing = set()
    changed = set()

    if not profile.primary_sources:

        reasons.append(
            "no_primary_strategy"
        )

    primary_articles = []

    for source in profile.primary_sources:

        pending = [source.url]
        visited = set()

        while pending:

            url = pending.pop()

            if url in visited:
                continue

            visited.add(url)

            observation = observations.get(url)

            if observation is None:

                missing.add(url)

                continue

            if not observation.success:

                failed.add(url)

                continue

            # Root source must match its learned parser.
            if url == source.url:

                if (
                    observation.kind != source.kind

                    or observation.parser_id
                    != source.parser_id

                    or observation.parser_version
                    != source.parser_version

                    or (
                        source.structure_signature
                        and observation.structure_signature
                        != source.structure_signature
                    )
                ):

                    changed.add(url)

            articles = discovery.source_articles.get(
                url, ()
            )

            primary_articles.extend(
                articles
            )

            # Check date quality for each executed
            # primary source and pagination member.
            urls = {
                article.url
                for article in articles
            }

            valid_dated = {
                item_url

                for item_url, dates in
                publication_map(articles).items()

                if any(
                    date <= checked_at
                    for date in dates
                )
            }

            if urls:

                quality = (
                    len(valid_dated) / len(urls)
                )

                if quality < config.min_date_quality:

                    reasons.append(
                        f"low_date_quality:{url}"
                    )

            pending.extend(
                pagination.get(url, ())
            )

    if missing:

        reasons.append(
            "missing_primary_sources"
        )

    if failed:

        reasons.append(
            "failed_primary_sources"
        )

    if changed:

        reasons.append(
            "source_structure_changed"
        )

    if discovery.truncated:

        reasons.append(
            "source_budget_exhausted"
        )

    confirmed = recent_urls(
        primary_articles,
        checked_at=checked_at,
        hours=hours,
    )

    all_urls = {
        article.url
        for article in primary_articles
    }

    dated_urls = {
        url

        for url, dates in
        publication_map(primary_articles).items()

        if any(
            date <= checked_at
            for date in dates
        )
    }

    date_quality = (
        len(dated_urls) / len(all_urls)
        if all_urls
        else 0.0
    )

    # Empty results are not proof of a broken source.
    # They trigger additional verification.
    if not confirmed:

        reasons.append(
            "empty_recent_result"
        )

    valid = not reasons

    return ValidationResult(
        valid=valid,

        requires_recovery=not valid,

        reasons=tuple(
            dict.fromkeys(reasons)
        ),

        failed_sources=tuple(sorted(failed)),

        missing_sources=tuple(sorted(missing)),

        changed_sources=tuple(sorted(changed)),

        confirmed_articles=len(confirmed),

        date_quality=date_quality,
    )


def audit_coverage(
    candidate: SourceDiscovery,
    reference: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int = 24,
    config: CoverageConfig | None = None,
) -> CoverageAudit:
    """
    Compare a fast execution with a broader reference scan.

    Both inputs must use the same fixed scan timestamp
    and requested time window.
    """

    config = config or CoverageConfig.from_env()

    checked_at = validate_window(
        checked_at,
        hours,
    )

    candidate_urls = recent_urls(
        candidate.articles,
        checked_at=checked_at,
        hours=hours,
    )

    reference_urls = recent_urls(
        reference.articles,
        checked_at=checked_at,
        hours=hours,
    )

    matched = candidate_urls & reference_urls

    missing = reference_urls - candidate_urls

    extra = candidate_urls - reference_urls

    candidate_dates = publication_map(
        candidate.articles
    )

    reference_dates = publication_map(
        reference.articles
    )

    conflicts = sum(
        candidate_dates[url]
        != reference_dates[url]

        or len(candidate_dates[url]) != 1

        or len(reference_dates[url]) != 1

        for url in matched
    )

    reasons = []

    usable = True

    if reference.truncated:

        usable = False

        reasons.append(
            "reference_truncated"
        )

    if (
        not reference.observations

        or reference.errors

        or any(
            not observation.success
            for observation in reference.observations
        )
    ):

        usable = False

        reasons.append(
            "reference_incomplete"
        )

    if not reference_urls:

        usable = False

        reasons.append(
            "empty_reference"
        )

    recall = (
        len(matched) / len(reference_urls)
        if usable
        else None
    )

    if candidate.truncated:

        reasons.append(
            "candidate_truncated"
        )

    if (
        not candidate.observations

        or candidate.errors

        or any(
            not observation.success
            for observation in candidate.observations
        )
    ):

        reasons.append(
            "candidate_source_failure"
        )

    if conflicts:

        reasons.append(
            "publication_date_conflicts"
        )

    if (
        recall is not None
        and recall < config.min_recall
    ):

        reasons.append(
            "recall_below_threshold"
        )

    passed = (
        usable
        and not reasons
    )

    return CoverageAudit(
        checked_at=checked_at,

        hours=hours,

        usable=usable,

        passed=passed,

        reference_count=len(reference_urls),

        candidate_count=len(candidate_urls),

        matched_count=len(matched),

        missing_count=len(missing),

        extra_count=len(extra),

        conflicting_dates=conflicts,

        recall=recall,

        reasons=tuple(reasons),
    )


def apply_coverage_audit(
    profile: SiteProfile,
    audit: CoverageAudit,
) -> SiteProfile:
    """
    Persist aggregate audit information only.

    No article URLs or publication history are stored.
    """

    if not audit.usable:

        return profile

    if audit.recall is None:

        return profile

    # Do not mix observations from different windows.
    if (
        profile.learned_window_hours
        != audit.hours
    ):

        return profile

    if (
        profile.last_audit_at is not None

        and audit.checked_at
        < profile.last_audit_at
    ):

        return profile

    return replace(
        profile,

        coverage_estimate=audit.recall,

        audit_window_hours=audit.hours,

        last_audit_at=audit.checked_at,
    )
