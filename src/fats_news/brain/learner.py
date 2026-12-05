import math
import os

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from fats_news.brain.compiler import (
    DIRECT_SOURCE_KINDS,
    compile_strategy,
)

from fats_news.brain.models import (
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.brain.store import (
    encode_profile,
    site_key,
)

from fats_news.discovery.sources import (
    SourceDiscovery,
)

from fats_news.parsers.dates import (
    parse_publication_date,
)


@dataclass(slots=True, frozen=True)
class LearningConfig:

    alpha: float = 0.25

    def __post_init__(self):

        if (
            not math.isfinite(self.alpha)
            or not 0 < self.alpha <= 1
        ):
            raise ValueError(
                "Learning alpha must be in (0, 1]"
            )

    @classmethod
    def from_env(cls):

        return cls(
            alpha=float(
                os.getenv(
                    "FAST_NEWS_LEARNING_ALPHA",
                    "0.25",
                )
            )
        )


def ewma(
    previous: float,
    observed: float,
    alpha: float,
) -> float:
    """
    Exponentially weighted moving average.

    Constant memory, independent of scan count.
    """

    if not 0 < alpha <= 1:
        raise ValueError("Invalid learning alpha")

    if not (
        math.isfinite(previous)
        and math.isfinite(observed)
    ):
        raise ValueError("Non-finite learning metric")

    return (
        previous * (1.0 - alpha)
        + observed * alpha
    )


def learn_strategy(
    profile: SiteProfile | None,
    target_url: str,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int = 24,
    duration_ms: float = 0.0,
    config: LearningConfig | None = None,
) -> SiteProfile:
    """
    Learn from live source observations.

    Rules:
      - Never persist historical article URLs.
      - Never penalize unexecuted sources.
      - Never overwrite a valid strategy after one failure.
      - Never compare yields from incompatible time windows.
      - Never infer complete site coverage from partial scans.
    """

    config = config or LearningConfig.from_env()

    alpha = config.alpha

    if hours <= 0:
        raise ValueError("Invalid time window")

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError(
            "Scan timestamp must be timezone-aware"
        )

    if not math.isfinite(duration_ms) or duration_ms < 0:
        raise ValueError("Invalid scan duration")

    checked_at = checked_at.astimezone(
        timezone.utc
    )

    origin = site_key(target_url)

    if profile is not None:

        if site_key(profile.site_url) != origin:
            raise ValueError(
                "Cannot learn across different origins"
            )

    # Compile only the current live observations.
    fresh = compile_strategy(
        origin,
        discovery,
        checked_at=checked_at,
        hours=hours,
        duration_ms=duration_ms,
    )

    # First scan creates the initial strategy.
    if profile is None:
        return fresh

    previous_by_url = {
        source.url: source
        for source in profile.sources
    }

    fresh_by_url = {
        source.url: source
        for source in fresh.sources
    }

    observed = {
        item.url: item
        for item in discovery.observations
        if site_key(item.url) in {origin, *(site_key(url) for url in fresh.authorized_source_roots)}
    }

    # Temporary source aliases and pagination graph.
    aliases = {
        item.final_url: item.url
        for item in observed.values()
        if item.final_url
    }

    def observed_url(url: str) -> str:

        if url in observed:
            return url

        return aliases.get(url, url)

    pagination = defaultdict(set)

    for edge in discovery.edges:

        if edge.relation != "pagination":
            continue

        parent = observed_url(edge.parent_url)
        child = observed_url(edge.child_url)

        if parent in observed and child in observed:

            pagination[parent].add(child)

    def members(root: str) -> set[str]:

        visited = set()
        pending = [root]

        while pending:

            current = pending.pop()

            if current in visited:
                continue

            visited.add(current)

            pending.extend(
                pagination.get(current, ())
            )

        return visited

    cutoff = checked_at - timedelta(
        hours=hours
    )

    # Article URLs exist in temporary RAM only.
    def recent_urls(root: str) -> set[str]:

        result = set()

        for member in members(root):

            for article in discovery.source_articles.get(
                member, ()
            ):

                published = parse_publication_date(
                    article.published_at
                )

                if (
                    published is not None
                    and cutoff <= published <= checked_at
                ):
                    result.add(article.url)

        return result

    def compatible(
        previous: SourcePlan,
        current: SourcePlan,
    ) -> bool:

        if previous.kind != current.kind:
            return False

        if previous.parser_id != current.parser_id:
            return False

        if (
            previous.parser_version
            != current.parser_version
        ):
            return False

        if (
            previous.structure_signature
            and previous.structure_signature
            != current.structure_signature
        ):
            return False

        return True

    def source_healthy(source: SourcePlan) -> bool:

        observation = observed.get(source.url)

        current = fresh_by_url.get(source.url)

        return bool(
            observation is not None
            and observation.success
            and current is not None
            and current.success_rate == 1.0
            and compatible(source, current)
        )

    primary_sources = profile.primary_sources

    all_primary_observed = bool(
        primary_sources
    ) and all(
        source_healthy(source)
        for source in primary_sources
    )

    comparable_window = (
        profile.learned_window_hours == hours
    )

    comparable_yield = (
        all_primary_observed
        and comparable_window
        and not discovery.truncated
    )

    # Compute marginal yield using stable strategy order.
    primary_union = set()

    marginal_metrics = {}

    if comparable_yield:

        for source in primary_sources:

            urls = recent_urls(source.url)

            unique_count = len(
                urls - primary_union
            )

            overlap = (
                len(urls & primary_union) / len(urls)
                if urls
                else None
            )

            marginal_metrics[source.url] = (
                unique_count,
                overlap,
            )

            primary_union.update(urls)

    updated = []

    for previous in profile.sources:

        observation = observed.get(
            previous.url
        )

        # Skipped or unexecuted sources are unchanged.
        if observation is None:

            updated.append(previous)

            continue

        current = fresh_by_url.get(
            previous.url
        )

        mismatch = bool(
            observation.success
            and (
                current is None
                or not compatible(previous, current)
            )
        )

        healthy = source_healthy(previous)

        latency = (
            current.mean_latency_ms
            if current is not None
            else max(0.0, observation.duration_ms)
        )

        changes = {
            "observations": (
                previous.observations + 1
            ),

            "success_rate": ewma(
                previous.success_rate,
                float(healthy),
                alpha,
            ),

            "mean_latency_ms": ewma(
                previous.mean_latency_ms,
                latency,
                alpha,
            ),

            "consecutive_failures": (
                0
                if healthy
                else previous.consecutive_failures + 1
            ),

            "structure_mismatches": (
                previous.structure_mismatches
                + int(mismatch)
            ),
        }

        if healthy:

            changes["date_quality"] = ewma(
                previous.date_quality,
                current.date_quality,
                alpha,
            )

            changes["observed_window_hours"] = ewma(
                previous.observed_window_hours,
                current.observed_window_hours,
                alpha,
            )

            changes["coverage_groups"] = tuple(
                sorted(
                    set(previous.coverage_groups)
                    | set(current.coverage_groups)
                )
            )

            if comparable_yield:

                if previous.url in marginal_metrics:

                    unique, overlap = (
                        marginal_metrics[previous.url]
                    )

                else:

                    urls = recent_urls(previous.url)

                    unique = len(
                        urls - primary_union
                    )

                    overlap = (
                        len(urls & primary_union) / len(urls)
                        if urls
                        else None
                    )

                changes["mean_unique_yield"] = ewma(
                    previous.mean_unique_yield,
                    float(unique),
                    alpha,
                )

                if overlap is not None:

                    changes["mean_overlap_ratio"] = (
                        overlap
                        if previous.mean_overlap_ratio is None
                        else ewma(
                            previous.mean_overlap_ratio,
                            overlap,
                            alpha,
                        )
                    )

        # Preserve the old parser configuration if the
        # current structure is incompatible.
        updated.append(
            replace(
                previous,
                **changes,
            )
        )

    # Learn previously unknown sources.
    # Existing primary sources are never demoted
    # automatically from one partial observation.
    next_priority = (
        max(
            (source.priority for source in updated),
            default=0,
        )
        + 1
    )

    for candidate in fresh.sources:

        if candidate.url in previous_by_url:
            continue

        role = candidate.role

        unique_yield = candidate.mean_unique_yield

        overlap = candidate.mean_overlap_ratio

        if candidate.kind in DIRECT_SOURCE_KINDS:

            urls = recent_urls(candidate.url)

            if comparable_yield:

                unique_yield = float(
                    len(urls - primary_union)
                )

                overlap = (
                    len(urls & primary_union) / len(urls)
                    if urls
                    else None
                )

                if unique_yield > 0:

                    role = PlanRole.PRIMARY

                    primary_union.update(urls)

                else:

                    role = PlanRole.FALLBACK

            else:

                # Insufficient evidence for promotion.
                role = PlanRole.FALLBACK

                unique_yield = 0.0

                overlap = None

        updated.append(
            replace(
                candidate,
                role=role,
                priority=next_priority,
                mean_unique_yield=unique_yield,
                mean_overlap_ratio=overlap,
            )
        )

        next_priority += 1

    result = replace(
        profile,

        sources=tuple(updated),
        authorized_source_roots=fresh.authorized_source_roots,

        scans=profile.scans + 1,

        successful_scans=(
            profile.successful_scans
            + int(
                any(
                    item.success
                    for item in observed.values()
                )
            )
        ),

        mean_duration_ms=ewma(
            profile.mean_duration_ms,
            duration_ms,
            alpha,
        ),

        last_validated_at=(
            checked_at
            if (
                all_primary_observed
                and not discovery.truncated
            )
            else profile.last_validated_at
        ),
    )

    # Enforce bounded persistent memory.
    encode_profile(result)

    return result
