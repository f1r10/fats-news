import hashlib
import json

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fats_news.brain.models import (
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.brain.store import (
    encode_profile,
    site_key,
)

from fats_news.core.models import SourceKind

from fats_news.discovery.sources import (
    SourceDiscovery,
    SourceObservation,
)

from fats_news.parsers.dates import (
    parse_publication_date,
)


DIRECT_SOURCE_KINDS = {
    SourceKind.NEWS_SITEMAP,
    SourceKind.RSS,
    SourceKind.ATOM,
    SourceKind.JSON_API,
    SourceKind.HTML_LISTING,
}


@dataclass(slots=True)
class Candidate:

    observation: SourceObservation

    recent_urls: set[str]

    date_quality: float

    observed_window_hours: float

    coverage_groups: tuple[str, ...]

    latency_ms: float

    success_rate: float

    pagination_mode: str | None = None

    parent_url: str | None = None

    relation: str | None = None

    def score(
        self,
        covered_urls: set[str],
    ) -> float:
        """
        Marginal verified yield per second.

        Redundant URLs do not increase utility.
        """

        unique_count = len(
            self.recent_urls - covered_urls
        )

        cost = max(
            self.latency_ms / 1000,
            0.001,
        )

        return (
            unique_count
            * self.date_quality
            * self.success_rate
            / cost
        )


def collect_candidate(
    observation: SourceObservation,
    discovery: SourceDiscovery,
    member_urls: set[str],
    observations_by_url: dict[str, SourceObservation],
    *,
    checked_at: datetime,
    hours: int,
) -> Candidate:

    cutoff = checked_at - timedelta(hours=hours)

    all_urls = set()
    dated_urls = set()
    recent_urls = set()

    publication_dates = []
    groups = set()

    latency_ms = 0.0
    successful_members = 0

    for url in sorted(member_urls):

        member = observations_by_url.get(url)

        if member is not None:

            latency_ms += max(
                0.0,
                member.duration_ms,
            )

            successful_members += int(
                member.success
            )

        for article in discovery.source_articles.get(
            url, ()
        ):

            all_urls.add(article.url)

            published = parse_publication_date(
                article.published_at
            )

            if (
                published is not None
                and published <= checked_at
            ):

                dated_urls.add(article.url)

                publication_dates.append(
                    published
                )

                if cutoff <= published:
                    recent_urls.add(article.url)

            language = article.metadata.get(
                "language"
            )

            if (
                isinstance(language, str)
                and language.strip()
            ):

                groups.add(
                    f"language:{language.strip().lower()}"
                )

    date_quality = (
        len(dated_urls) / len(all_urls)
        if all_urls
        else 0.0
    )

    observed_window = (
        (
            checked_at - min(publication_dates)
        ).total_seconds() / 3600

        if publication_dates
        else 0.0
    )

    return Candidate(
        observation=observation,
        recent_urls=recent_urls,
        date_quality=date_quality,
        observed_window_hours=observed_window,
        coverage_groups=tuple(sorted(groups)),
        latency_ms=latency_ms,
        success_rate=(
            successful_members / len(member_urls)
            if member_urls
            else 0.0
        ),
        pagination_mode=(
            "follow_next_link"
            if len(member_urls) > 1
            else None
        ),
    )


def compile_strategy(
    target_url: str,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int = 24,
    duration_ms: float = 0.0,
    retain_redundant_html: bool = True,
) -> SiteProfile:
    """
    Convert one discovery run into compact strategy memory.

    No article URLs or document bodies are persisted.

    Coverage against the complete website is not assumed.
    """

    if hours <= 0:
        raise ValueError("Invalid time window")

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError(
            "Scan timestamp must be timezone-aware"
        )

    checked_at = checked_at.astimezone(
        timezone.utc
    )

    origin = site_key(target_url)

    from fats_news.discovery.federation import validate_external_roots
    external_roots = validate_external_roots(origin, discovery.authorized_source_roots)
    allowed_origins = {origin, *(site_key(url) for url in external_roots)}
    observations_by_url = {}

    for observation in discovery.observations:

        if site_key(observation.url) not in allowed_origins:
            continue

        observations_by_url[
            observation.url
        ] = observation

    # Resolve redirect aliases to observed source URLs.
    aliases = {}

    for url, observation in observations_by_url.items():

        if observation.final_url:

            aliases.setdefault(
                observation.final_url,
                url,
            )

    def observed_url(url: str) -> str:

        if url in observations_by_url:
            return url

        return aliases.get(url, url)

    # Build temporary graph.
    parents = defaultdict(list)
    pagination = defaultdict(set)
    pagination_children = set()

    for edge in discovery.edges:

        parent = observed_url(edge.parent_url)
        child = observed_url(edge.child_url)

        if child not in observations_by_url:
            continue

        if site_key(parent) != site_key(child) or site_key(parent) not in allowed_origins:
            continue

        parents[child].append(
            (parent, edge.relation)
        )

        if (
            edge.relation == "pagination"
            and parent in observations_by_url
        ):

            pagination[parent].add(child)
            pagination_children.add(child)

    def collect_members(root: str) -> set[str]:

        visited = set()
        pending = [root]

        while pending:

            url = pending.pop()

            if url in visited:
                continue

            visited.add(url)

            pending.extend(
                pagination.get(url, ())
            )

        return visited

    eligible = {
        url
        for url, observation in
        observations_by_url.items()

        if (
            observation.success
            and observation.parser_id
            and observation.kind in DIRECT_SOURCE_KINDS
        )
    }

    # Persist pagination entry points, not every old page.
    roots = sorted(
        eligible - pagination_children
    )

    represented = set()
    groups_by_root = {}

    for root in roots:

        members = collect_members(root)

        groups_by_root[root] = members
        represented.update(members)

    # Recover from unusual cyclic pagination structures.
    for url in sorted(eligible - represented):

        if url in represented:
            continue

        members = collect_members(url)

        groups_by_root[url] = members
        represented.update(members)

    # Marginal URL yield alone can discard a corroborating source. Learn
    # which reusable sources have supplied contradictory publication dates,
    # never the individual article URLs or timestamps in the persisted plan.
    publication_sources = defaultdict(lambda: defaultdict(set))
    cutoff = checked_at - timedelta(hours=hours)
    for source_url, articles in discovery.source_articles.items():
        if source_url not in eligible:
            continue
        for article in articles:
            if article.published_at is not None:
                stamp = parse_publication_date(article.published_at)
                if stamp is not None:
                    publication_sources[article.url][source_url].add(stamp)
            for raw in article.metadata.get("publication_candidates", ()):
                stamp = parse_publication_date(raw)
                if stamp is not None:
                    publication_sources[article.url][source_url].add(stamp)
    corroboration_sources = set()
    for by_source in publication_sources.values():
        dates = set().union(*by_source.values())
        if len(by_source) > 1 and len(dates) > 1 and any(cutoff <= d <= checked_at for d in dates):
            corroboration_sources.update(by_source)

    candidates = []

    for root, members in groups_by_root.items():

        candidate = collect_candidate(
            observations_by_url[root],
            discovery,
            members,
            observations_by_url,
            checked_at=checked_at,
            hours=hours,
        )

        if members & corroboration_sources:
            candidate.coverage_groups = tuple(sorted(set(candidate.coverage_groups) | {"publication:corroboration"}))

        if parents[root]:

            candidate.parent_url, candidate.relation = (
                sorted(parents[root])[0]
            )

        if pagination.get(root):

            candidate.pagination_mode = (
                "follow_next_link"
            )

        candidates.append(candidate)

    plans = []
    covered_urls = set()

    remaining = list(candidates)

    def make_plan(
        candidate: Candidate,
        role: PlanRole,
        unique_yield: int,
        overlap_ratio: float | None,
    ) -> SourcePlan:

        observation = candidate.observation

        return SourcePlan(
            url=observation.url,
            kind=observation.kind,
            parser_id=observation.parser_id,
            parser_version=(
                observation.parser_version or 1
            ),
            role=role,
            structure_signature=(
                observation.structure_signature
            ),
            priority=len(plans) + 1,
            observations=1,
            success_rate=candidate.success_rate,
            mean_latency_ms=candidate.latency_ms,
            mean_unique_yield=float(unique_yield),
            date_quality=candidate.date_quality,
            observed_window_hours=(
                candidate.observed_window_hours
            ),
            parent_url=candidate.parent_url,
            relation=candidate.relation,
            coverage_groups=candidate.coverage_groups,
            mean_overlap_ratio=overlap_ratio,
            pagination_mode=candidate.pagination_mode,
        )

    # Greedy marginal-coverage selection.
    while remaining:

        remaining.sort(
            key=lambda candidate: (
                -candidate.score(covered_urls),
                candidate.observation.url,
            )
        )

        candidate = remaining[0]

        unique_urls = (
            candidate.recent_urls - covered_urls
        )

        if not unique_urls:
            break

        if candidate.score(covered_urls) <= 0:
            break

        remaining.pop(0)

        overlap_ratio = (
            len(
                candidate.recent_urls
                & covered_urls
            )
            / len(candidate.recent_urls)
        )

        plans.append(
            make_plan(
                candidate,
                PlanRole.PRIMARY,
                len(unique_urls),
                overlap_ratio,
            )
        )

        covered_urls.update(
            candidate.recent_urls
        )

    # Preserve alternatives, including empty feeds.
    # One cold scan cannot prove permanent redundancy.
    for candidate in remaining:

        overlap_ratio = (
            len(
                candidate.recent_urls
                & covered_urls
            )
            / len(candidate.recent_urls)

            if candidate.recent_urls
            else None
        )

        plans.append(
            make_plan(
                candidate,
                (PlanRole.PRIMARY if retain_redundant_html and candidate.observation.kind == SourceKind.HTML_LISTING
                 and candidate.recent_urls and any(p.kind == SourceKind.HTML_LISTING for p in plans)
                 and sum(c.observation.kind == SourceKind.HTML_LISTING for c in candidates) > 1
                 else PlanRole.FALLBACK),
                len(
                    candidate.recent_urls
                    - covered_urls
                ),
                overlap_ratio,
            )
        )

    planned_urls = {
        plan.url for plan in plans
    }

    for url, observation in sorted(
        observations_by_url.items()
    ):

        if url in planned_urls:
            continue

        if not observation.success:
            continue

        if not observation.parser_id:
            continue

        if observation.kind == SourceKind.SITEMAP_INDEX:

            role = PlanRole.INVENTORY

        elif observation.kind == SourceKind.URL_SITEMAP:

            role = PlanRole.EXPLORATION

        else:
            continue

        parent_url = None
        relation = None

        if parents[url]:

            parent_url, relation = (
                sorted(parents[url])[0]
            )

        plans.append(
            SourcePlan(
                url=url,
                kind=observation.kind,
                parser_id=observation.parser_id,
                parser_version=(
                    observation.parser_version or 1
                ),
                role=role,
                structure_signature=(
                    observation.structure_signature
                ),
                priority=len(plans) + 1,
                observations=1,
                success_rate=1.0,
                mean_latency_ms=max(
                    0.0,
                    observation.duration_ms,
                ),
                parent_url=parent_url,
                relation=relation,
            )
        )

    # Store only a compact inventory fingerprint.
    inventory_edges = sorted({
        (
            edge.parent_url,
            edge.child_url,
        )
        for edge in discovery.edges
        if edge.relation == "sitemap_child"
    })

    signature = hashlib.sha256(
        json.dumps(
            inventory_edges,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    profile = SiteProfile(
        site_url=origin,
        authorized_source_roots=external_roots,
        sources=tuple(plans),
        scans=1,
        successful_scans=int(
            any(
                observation.success
                for observation in
                observations_by_url.values()
            )
        ),
        mean_duration_ms=duration_ms,
        inventory_signature=signature,
        learned_window_hours=hours,

        # Compilation is not an independent coverage audit.
        confidence=0.0,
        coverage_estimate=None,
        last_audit_at=None,
        last_validated_at=None,
        last_learned_at=checked_at,
    )

    # Enforce configured memory limits.
    # Never silently discard important sources.
    encode_profile(profile)

    return profile
