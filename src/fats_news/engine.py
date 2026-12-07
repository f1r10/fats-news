import hashlib
import json
import os
import sqlite3
import time

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

import httpx

from fats_news.brain.coverage import (
    CoverageAudit,
    ValidationResult,
    apply_coverage_audit,
    audit_coverage,
    validate_execution,
)

from fats_news.brain.learner import learn_strategy
from fats_news.brain.patterns import learn_url_patterns

from fats_news.brain.temporal import (
    live_horizon_supports,
)

from fats_news.brain.models import SiteProfile

from fats_news.brain.planner import (
    ExecutionPlan,
    create_execution_plan,
)

from fats_news.brain.recovery import recover_strategy

from fats_news.brain.store import (
    BrainError,
    BrainStore,
    ProfileLimitExceeded,
    encode_profile,
    site_key,
)

from fats_news.core.client import HTTPClient

from fats_news.core.models import (
    DiscoveryReport,
    ScanMetrics,
    ScanMode,
    SourceKind,
)

from fats_news.discovery.homepage import (
    discover_homepage,
    discover_robots,
)

from fats_news.discovery.homepage import (
    AccessPolicy,
    HomepageDiscovery,
)

from fats_news.discovery.sources import (
    SourceDiscovery,
    discover_sources,
    source_priority,
)

from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles


@dataclass(slots=True)
class EngineResult:

    report: DiscoveryReport

    plan: ExecutionPlan

    profile: SiteProfile | None = None

    validation: ValidationResult | None = None

    audit: CoverageAudit | None = None

    reasons: list[str] = field(default_factory=list)

    brain_saved: bool = False


def inventory_signature(
    discovery: SourceDiscovery,
) -> str:

    edges = sorted({
        (
            edge.parent_url,
            edge.child_url,
        )

        for edge in discovery.edges

        if edge.relation == "sitemap_child"
    })

    return hashlib.sha256(
        json.dumps(
            edges,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


from fats_news.core.publication_context import (
    bind_publication,
    isolated_publication_scan,
    select_publication_settings,
)


def strategy_signature(profile: SiteProfile):

    return {
        (
            source.url,
            source.kind,
            source.parser_id,
            source.parser_version,
            source.structure_signature,
            source.pagination_mode,
        )

        for source in profile.primary_sources
    }


def combine_discoveries(
    *results: SourceDiscovery,
) -> SourceDiscovery:

    combined = SourceDiscovery()

    observations = {}

    for result in results:

        combined.articles.extend(
            result.articles
        )

        combined.discovered_urls.extend(
            result.discovered_urls
        )

        combined.executed_urls.extend(
            result.executed_urls
        )

        combined.edges.extend(
            result.edges
        )

        combined.errors.extend(
            result.errors
        )

        combined.truncated |= result.truncated
        combined.pagination_incomplete |= result.pagination_incomplete
        combined.split_inventory_used |= result.split_inventory_used
        combined.authorized_source_roots = tuple(sorted(set(
            combined.authorized_source_roots + result.authorized_source_roots
        )))

        for observation in result.observations:

            previous = observations.get(
                observation.url
            )

            # Preserve a successful live observation if
            # a second request in the same scan fails.
            if (
                previous is None
                or observation.success
                or not previous.success
            ):

                observations[observation.url] = (
                    observation
                )

                if observation.success:

                    combined.source_articles[
                        observation.url
                    ] = list(
                        result.source_articles.get(
                            observation.url,
                            (),
                        )
                    )

    combined.observations = list(
        observations.values()
    )

    combined.discovered_urls = list(
        dict.fromkeys(combined.discovered_urls)
    )

    combined.executed_urls = list(
        dict.fromkeys(combined.executed_urls)
    )

    combined.edges = list(
        dict.fromkeys(combined.edges)
    )

    combined.errors = list(
        dict.fromkeys(combined.errors)
    )

    return combined


class NewsEngine:

    def __init__(
        self,
        *,
        brain: BrainStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_sources: int | None = None,
        max_requests: int = 500,
        max_total_bytes: int = 100 * 1024 * 1024,
        max_elapsed_seconds: float = 120.0,
        max_source_documents: int = 150,
    ):

        self.brain = (
            brain
            if brain is not None
            else BrainStore()
        )

        self.transport = transport
        self.max_requests = max_requests
        self.max_total_bytes = max_total_bytes
        self.max_elapsed_seconds = max_elapsed_seconds
        self.max_source_documents = max_source_documents

        self.max_sources = (
            max_sources
            if max_sources is not None
            else int(
                os.getenv(
                    "FAST_NEWS_MAX_SCAN_SOURCES",
                    "100",
                )
            )
        )

        if self.max_sources < 1:
            raise ValueError("Invalid source budget")

    async def _cold(
        self,
        client: HTTPClient,
        target: str,
        *,
        checked_at: datetime,
        hours: int,
        policy: AccessPolicy | None = None,
        homepage: HomepageDiscovery | None = None,
        prefer_wordpress: bool = False,
    ) -> SourceDiscovery:

        if homepage is None:

            homepage = await discover_homepage(
                client,
                target,
                policy=policy,
                allow_origin_change=False,
            )

        from fats_news.discovery.publisher_catalog import catalog_sources
        try:
            hints = catalog_sources(homepage.policy)
        except (ValueError, OSError) as exc:
            # Invalid optional catalog data must not prevent ordinary discovery.
            hints = []
            homepage.errors.append(f"Publisher catalog: {exc}")
        try:
            catalog_listings = catalog_sources(homepage.policy, listing=True)
        except (ValueError, OSError) as exc:
            catalog_listings = []
            homepage.errors.append(f"Publisher catalog listing hints: {exc}")
        # A known listing must not wait until a large sitemap inventory has
        # exhausted the shared budget. Explicit reference/audit runs retain
        # their previous broad-discovery ordering.
        early_listings = catalog_listings if prefer_wordpress else []

        result = await discover_sources(
            client,

            list(dict.fromkeys(list(homepage.policy.authorized_source_roots) + hints + early_listings + homepage.candidate_urls)),

            homepage.policy,

            hours=hours,

            now=checked_at,

            max_sources=self.max_sources,
            prefer_wordpress=prefer_wordpress,
            html_listing_urls=set(early_listings),
            early_listing_urls=set(early_listings),
            preferred_root_urls=set(hints),
            reserve_recovery=prefer_wordpress,
        )

        result.errors = list(
            dict.fromkeys(
                homepage.errors + result.errors
            )
        )

        confirmed = classify_articles(
            merge_articles(result.articles),
            hours=hours,
            now=checked_at,
        )

        has_recent = any(
            item.date_status.value == "CONFIRMED"
            for item in confirmed
        )

        if (
            not has_recent
            and not client.resource_limited
            and homepage.policy.allowed
            and not client.rate_limited(homepage.policy.root_url)
            and not client.access_blocked(homepage.policy.root_url)
            and not client.server_blocked(homepage.policy.root_url)
            and not homepage.feed_urls
        ):

            probes = [
                homepage.policy.root_url + suffix
                for suffix in (
                    "rss.xml",
                    "feed/",
                    "rss/",
                    "export/rss/first.xml",
                )
            ]

            probes = [
                url for url in probes
                if url not in result.executed_urls
                and homepage.policy.permits(url)
            ]

            if probes:

                feeds = await discover_sources(
                    client,
                    probes,
                    homepage.policy,
                    hours=hours,
                    now=checked_at,
                    max_sources=len(probes),
                )

                from urllib.parse import urlsplit

                upgrades = []

                for item in feeds.observations:

                    prefix = "ValueError: URL blocked by access policy: "

                    if not (item.error or "").startswith(prefix):
                        continue

                    destination = urlsplit(
                        item.error[len(prefix):]
                    )

                    original = urlsplit(
                        homepage.policy.root_url
                    )

                    if (
                        original.scheme == "https"
                        and destination.scheme == "http"
                        and destination.hostname == original.hostname
                        and destination.port in (None, 80)
                        and not destination.username
                        and not destination.password
                    ):

                        secure = destination._replace(
                            scheme="https",
                            netloc=original.netloc,
                        ).geturl()

                        if homepage.policy.permits(secure):
                            upgrades.append(secure)

                upgrades = list(dict.fromkeys(upgrades))

                if upgrades:

                    recovered = await discover_sources(
                        client,
                        upgrades,
                        homepage.policy,
                        hours=hours,
                        now=checked_at,
                        max_sources=len(upgrades),
                    )

                    feeds = combine_discoveries(
                        feeds,
                        recovered,
                    )

                if any(
                    item.success
                    for item in feeds.observations
                ):

                    result = combine_discoveries(
                        result, feeds
                    )

                    has_recent = any(
                        item.date_status.value == "CONFIRMED"
                        for item in classify_articles(
                            merge_articles(result.articles),
                            hours=hours,
                            now=checked_at,
                        )
                    )

        if (not has_recent and homepage.policy.allowed and not client.resource_limited
            and not client.rate_limited(homepage.policy.root_url)
            and not client.access_blocked(homepage.policy.root_url)
            and not client.server_blocked(homepage.policy.root_url)):

            known_urls = (
                list(homepage.candidate_urls)
                + list(result.executed_urls)
            )

            wordpress_hint = any(
                marker in url.lower()
                for url in known_urls
                for marker in (
                    "wp-sitemap",
                    "post-sitemap",
                    "wp-json",
                )
            )

            if wordpress_hint:

                endpoint = (
                    homepage.policy.root_url
                    + "?rest_route=/wp/v2/posts"
                    + "&per_page=100"
                    + "&orderby=date&order=desc"
                    + "&_fields=id,date_gmt,link,title"
                )

                if (
                    endpoint not in result.executed_urls
                    and homepage.policy.permits(endpoint)
                ):

                    api = await discover_sources(
                        client,
                        [endpoint],
                        homepage.policy,
                        hours=hours,
                        now=checked_at,
                        max_sources=1,
                    )

                    if any(
                        item.success
                        for item in api.observations
                    ):

                        result = combine_discoveries(
                            result,
                            api,
                        )

                        has_recent = any(
                            item.date_status.value == "CONFIRMED"
                            for item in classify_articles(
                                merge_articles(result.articles),
                                hours=hours,
                                now=checked_at,
                            )
                        )

        if (not has_recent and homepage.policy.allowed and not client.resource_limited
            and not client.rate_limited(homepage.policy.root_url)
            and not client.access_blocked(homepage.policy.root_url)
            and not client.server_blocked(homepage.policy.root_url)):

            # Prefer the homepage and the highest-priority
            # ordinary sitemap. No unbounded HTML crawl.

            ordinary = sorted(
                (
                    item.url
                    for item in result.observations
                    if item.success
                    and (item.kind == SourceKind.URL_SITEMAP
                         or (item.kind == SourceKind.NEWS_SITEMAP
                             and item.articles_found > item.dated_articles))
                    and item.items_found > 0
                    and homepage.policy.in_scope(item.url)
                ),
                key=lambda url: (
                    any(obs.url == url and obs.kind == SourceKind.NEWS_SITEMAP
                        for obs in result.observations),
                    source_priority(url, checked_at, hours),
                ),
                reverse=True,
            )

            # Date-shaped old sitemap files are only last-resort candidates.
            # Keep the fallback provisional rather than treating filenames as
            # publication proof. An explicit broad audit may still sample them.
            if prefer_wordpress:
                from fats_news.core.coverage_budget import archive_partition
                from datetime import timedelta
                boundary = checked_at - timedelta(hours=hours, days=2)
                ordinary = [u for u in ordinary if (part := archive_partition(u)) is None or part[2] > boundary]

            early_attempted = set(early_listings).intersection(result.executed_urls)
            listing_urls = list(dict.fromkeys(
                (
                    catalog_listings
                    + homepage.listing_urls[:1]
                    + [homepage.policy.root_url]
                    + ordinary[:(
                        1 if homepage.listing_urls else 2
                    )]
                )
            ))

            listing_urls = [
                url for url in listing_urls
                if homepage.policy.permits(url) and url not in early_attempted
            ]

            if listing_urls:

                extracted = await discover_sources(
                    client,
                    listing_urls,
                    homepage.policy,
                    hours=hours,
                    now=checked_at,
                    max_sources=len(listing_urls),
                    html_listing_urls=set(listing_urls),
                )

                result = combine_discoveries(
                    result,
                    extracted,
                )

        return result

    @isolated_publication_scan
    async def scan(
        self,
        target_url: str,
        *,
        hours: int = 24,
        now: datetime | None = None,
        force_cold: bool = False,
        force_audit: bool = False,
        no_learn: bool = False,
    ) -> EngineResult:

        started = time.perf_counter()

        target = site_key(target_url)

        checked_at = now or datetime.now(
            timezone.utc
        )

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

        metrics = ScanMetrics()

        brain_started = time.perf_counter()

        async with HTTPClient(
            metrics=metrics,

            transport=self.transport,
            max_requests=self.max_requests,
            max_total_bytes=self.max_total_bytes,
            max_elapsed_seconds=self.max_elapsed_seconds,
            max_source_documents=self.max_source_documents,
        ) as client:

            requested_target = target

            cached_alias = None

            if not force_cold:

                cached_alias = self.brain.get_alias(target)

                target = cached_alias or target

            metrics.brain_duration_ms += (
                time.perf_counter() - brain_started
            ) * 1000

            # Fresh robots validation on every scan.

            policy = await discover_robots(
                client,
                target,
            )

            target = site_key(policy.root_url)

            brain_started = time.perf_counter()

            previous = (
                None
                if force_cold
                else self.brain.load(
                    target,
                    resolve_alias=False,
                )
            )

            metrics.brain_duration_ms += (
                time.perf_counter() - brain_started
            ) * 1000

            homepage = None

            if previous is None:

                # Unknown sites may redirect only their homepage,
                # rather than robots.txt.

                homepage = await discover_homepage(
                    client,
                    target,
                    policy=policy,
                )

                policy = homepage.policy

                target = site_key(policy.root_url)

                brain_started = time.perf_counter()

                if not force_cold:

                    previous = self.brain.load(
                        target,
                        resolve_alias=False,
                    )

                metrics.brain_duration_ms += (
                    time.perf_counter() - brain_started
                ) * 1000

            from fats_news.discovery.federation import (
                configured_external_roots, authorize_external_sources,
            )
            configured_roots = configured_external_roots(target, requested_target)
            federation_changed = previous is not None and previous.authorized_source_roots != configured_roots
            await authorize_external_sources(client, policy, configured_roots)
            if federation_changed:
                # Revoke all old external strategies before any source request.
                # Rediscover from current exact approved endpoints, not stale URLs.
                previous = replace(previous,
                    sources=tuple(s for s in previous.sources if site_key(s.url) == target),
                    authorized_source_roots=policy.authorized_source_roots,
                    coverage_estimate=None, audit_window_hours=None,
                    last_audit_at=None, confidence=0.0,
                )

            brain_started = time.perf_counter()

            saved_zone = (
                previous.publication_timezone
                if previous is not None
                else None
            )

            saved_calendar = (
                previous.publication_calendar
                if previous is not None
                else None
            )

            publication_zone, publication_calendar = (
                select_publication_settings(
                    target,
                    requested_target,
                    saved_zone=saved_zone,
                    saved_calendar=saved_calendar,
                )
            )

            bind_publication(
                target,
                publication_zone,
                publication_calendar,
            )

            publication_changed = (
                previous is not None
                and (
                    saved_zone,
                    saved_calendar,
                ) != (
                    publication_zone,
                    publication_calendar,
                )
            )

            plan = create_execution_plan(
                previous,

                hours=hours,

                now=checked_at,

                force_audit=(
                    force_audit or publication_changed or federation_changed
                ),
            )

            metrics.brain_duration_ms += (
                time.perf_counter() - brain_started
            ) * 1000

            report = DiscoveryReport(
                target_url=target,

                checked_at=checked_at,

                time_window_hours=hours,

                mode=plan.mode,

                metrics=metrics,
            )

            result = EngineResult(
                report=report,

                plan=plan,

                profile=previous,

                reasons=list(plan.reasons),
            )

            if publication_changed:
                result.reasons.append(
                    "publication_configuration_changed"
                )

            reference = None

            if federation_changed:
                result.reasons.append("authorized_sources_changed")
                report.mode = ScanMode.RECOVERY

            if previous is None or federation_changed:

                discovery = await self._cold(
                    client,
                    target,
                    checked_at=checked_at,
                    hours=hours,
                    policy=policy,
                    homepage=homepage,
                    prefer_wordpress=not (
                        force_cold or force_audit
                    ),
                )

            else:

                # Always obtain fresh robots policy.
                # Do not download homepage on normal fast scans.
                # Fresh canonical robots policy already obtained.

                initial_urls = list(
                    dict.fromkeys(
                        plan.initial_urls
                        + plan.inventory_urls
                    )
                )

                # Only the known learned route uses conditional snapshots.
                # Independent cold/audit/recovery discovery remains uncached.
                snapshot_cache=None
                if (plan.mode==ScanMode.FAST and not no_learn and not force_audit
                        and not publication_changed and not federation_changed
                        and os.getenv("FAST_NEWS_DISABLE_SOURCE_CACHE")!="1"):
                    from fats_news.discovery.source_snapshot import SourceSnapshotCache,snapshot_path
                    snapshot_cache=SourceSnapshotCache(snapshot_path(self.brain.db_path))
                    client.source_snapshot_cache=snapshot_cache
                candidate = await discover_sources(
                    client,

                    initial_urls,

                    policy,

                    hours=hours,

                    now=checked_at,

                    max_sources=self.max_sources,

                    follow_indexes=False,
                    html_profile=previous,
                    expand_inventory_urls=plan.rolling_inventory_urls,
                    split_inventory=(plan.mode==ScanMode.FAST and not force_audit
                        and os.getenv("FAST_NEWS_SPLIT_LEARNED_INVENTORY")=="1"),
                )

                client.source_snapshot_cache=None
                if candidate.split_inventory_used:
                    report.diagnostic_counts["split_inventory_used"]=1
                if snapshot_cache is not None:
                    report.diagnostic_counts["source_snapshot_hits"]=snapshot_cache.hits
                    report.diagnostic_counts["source_snapshot_errors"]=snapshot_cache.errors

                candidate.errors.extend(
                    policy.errors
                )

                validation = validate_execution(
                    previous,

                    candidate,

                    checked_at=checked_at,

                    hours=hours,
                )

                result.validation = validation

                by_url = {
                    item.url: item

                    for item in candidate.observations
                }

                inventory_failed = any(
                    url not in by_url
                    or not by_url[url].success
                    for url in plan.inventory_urls
                )

                inventory_changed = False
                if plan.inventory_urls and not inventory_failed:
                    if len(plan.inventory_urls) == len(previous.inventory_sources):
                        inventory_changed = inventory_signature(candidate) != previous.inventory_signature
                    else:
                        # Compare the live children of rolling parents, not a
                        # partial inventory fingerprint against the full one.
                        known_urls = {s.url for s in previous.sources}
                        aliases = {o.final_url or o.url: o.url for o in candidate.observations}
                        observed_edges = {(aliases.get(e.parent_url, e.parent_url), e.child_url)
                                          for e in candidate.edges if e.relation == "sitemap_child"}
                        observed_children = {child for parent, child in observed_edges if parent in plan.inventory_urls}
                        primary_children = {s.url for s in previous.primary_sources if s.parent_url in plan.inventory_urls}
                        new_children = observed_children - known_urls
                        checked_new = {o.url for o in candidate.observations if o.success and o.kind in
                                       (SourceKind.NEWS_SITEMAP, SourceKind.RSS, SourceKind.ATOM, SourceKind.JSON_API)
                                       and o.articles_found == o.dated_articles}
                        if new_children and new_children <= checked_new:
                            result.reasons.append("rolling_inventory_expanded")
                        inventory_changed = bool(new_children - checked_new or primary_children - observed_children)

                wider_window = (
                    previous.learned_window_hours is None

                    or hours > previous.learned_window_hours
                )

                temporal_gap = False

                if wider_window:

                    live_support = (
                        previous.learned_window_hours is not None
                        and live_horizon_supports(
                            previous,
                            candidate,
                            checked_at=checked_at,
                            hours=hours,
                        )
                    )

                    fallback_failed = any(
                        url not in by_url
                        or not by_url[url].success
                        for url in plan.fallback_urls
                    )

                    temporal_gap = (
                        not live_support
                        or fallback_failed
                    )

                    if not temporal_gap:

                        result.reasons.append(
                            "live_temporal_horizon_supports_window"
                        )

                        result.reasons.append(
                            "temporal_coverage_provisional"
                        )

                needs_recovery = (
                    validation.requires_recovery

                    or plan.requires_discovery

                    or inventory_failed

                    or inventory_changed

                    or temporal_gap
                )

                if inventory_changed:

                    result.reasons.append(
                        "inventory_structure_changed"
                    )

                if inventory_failed:

                    result.reasons.append(
                        "inventory_check_failed"
                    )

                if temporal_gap:

                    result.reasons.append(
                        "extended_window_requires_verification"
                    )

                result.reasons.extend(
                    validation.reasons
                )

                parts = [candidate]

                if (policy.allowed and needs_recovery and not client.resource_limited and not client.rate_limited(target)
                    and not client.access_blocked(target)):

                    report.mode = ScanMode.RECOVERY

                    executed = set(
                        candidate.executed_urls
                    )

                    extra_urls = [
                        url

                        for url in (
                            plan.fallback_urls
                            + plan.exploration_urls
                        )

                        if url not in executed
                    ]

                    if extra_urls:

                        fallback = await discover_sources(
                            client,

                            extra_urls,

                            policy,

                            hours=hours,

                            now=checked_at,

                            max_sources=self.max_sources,

                            follow_indexes=False,
                            html_profile=previous,
                        )

                        parts.append(fallback)

                if (
                    policy.allowed
                    and not client.resource_limited
                    and not client.rate_limited(target)
                    and not client.access_blocked(target)
                    and (
                        needs_recovery
                        or plan.broad_audit_required
                    )
                ):

                    reference = await self._cold(
                        client,
                        target,
                        checked_at=checked_at,
                        hours=hours,
                        policy=policy,
                        homepage=homepage,
                        prefer_wordpress=not plan.broad_audit_required and not force_audit,
                    )

                    parts.append(reference)

                    if plan.broad_audit_required:

                        result.audit = audit_coverage(
                            candidate,

                            reference,

                            checked_at=checked_at,

                            hours=hours,
                        )

                        if not result.audit.passed:

                            result.reasons.extend(
                                result.audit.reasons
                            )

                elif not policy.allowed:

                    report.mode = ScanMode.RECOVERY

                    result.reasons.append(
                        "robots_policy_unavailable"
                    )

                discovery = combine_discoveries(
                    *parts
                )

            # Resolve only window-relevant explicit conflicts while the
            # guarded client is still open; retain original evidence.
            from fats_news.discovery.articles import resolve_publication_conflicts
            merged = merge_articles(discovery.articles)
            if policy.allowed and not client.resource_limited and not client.access_denial_seen:
                merged, resolution_errors = await resolve_publication_conflicts(
                    client, policy, previous or SiteProfile(site_url=target), merged,
                    checked_at=checked_at, hours=hours)
                discovery.errors.extend(resolution_errors)

        # Deduplicate and classify using one fixed timestamp for the scan.

        report.articles = classify_articles(
            merged,

            hours=hours,

            now=checked_at,
        )

        report.articles.sort(
            key=lambda article: (
                article.published_at is not None,

                article.published_at
                or datetime.min.replace(
                    tzinfo=timezone.utc
                ),

                article.url,
            ),

            reverse=True,
        )

        report.discovered_sources = (
            discovery.discovered_urls
        )

        report.executed_sources = (
            discovery.executed_urls
        )
        report.authorized_source_roots = list(policy.authorized_source_roots)
        report.external_source_hints = sorted(policy.external_source_hints)
        # Transient diagnostic evidence, never persisted to Brain.
        report.source_trace = [{
            "url": o.url, "final_url": o.final_url, "kind": o.kind.value,
            "parser_id": o.parser_id, "success": o.success, "http_status": o.http_status,
            "items": o.items_found, "dated": o.dated_articles, "recent": o.recent_articles,
            "bytes": o.content_bytes, "ms": round(o.duration_ms, 3), "error": o.error,
            "snapshot_revalidated":o.snapshot_revalidated,
        } for o in discovery.observations]

        report.errors = list(
            dict.fromkeys(discovery.errors)
        )
        # An audit must not certify coverage while a conflicting publication
        # timestamp could place a missing article within the requested window.
        from datetime import timedelta
        from fats_news.parsers.dates import parse_publication_date
        cutoff = checked_at - timedelta(hours=hours)
        unresolved = sum(1 for article in report.articles
            if article.metadata.get("publication_conflict") and any(
                cutoff <= stamp <= checked_at for raw in article.metadata.get("publication_candidates", ())
                if (stamp := parse_publication_date(raw)) is not None))
        if unresolved:
            report.errors.append(f"Publication dates remain unverified: {unresolved} window-relevant conflicts")
            result.reasons.append("publication_conflicts_unresolved")

        if policy.federation_failed:
            report.errors = list(dict.fromkeys(report.errors + policy.errors))
            discovery.truncated = True
            result.reasons.append("authorized_source_policy_unavailable")
        source_statuses = {
            item.http_status for item in discovery.observations
        }
        if reference is not None:
            source_statuses.update(
                item.http_status for item in reference.observations
            )
        access_failure = (bool(source_statuses & {401, 403, 429}) or client.access_denial_seen
                          or policy.federation_failed
                          or any(client.access_blocked(url) or client.rate_limited(url)
                                 for url in configured_roots))
        access_failure = (
            access_failure or client.rate_limited(target)
            or client.access_blocked(target)
        )
        error_text = " ".join(policy.errors + report.errors).lower()
        # Separate diagnostic classes without weakening the coverage gate.
        # A 404 from an advertised source is not necessarily an optional probe.
        from collections import Counter
        def category(message):
            value = message.lower()
            if 'coverage is provisional' in value or 'coverage may be incomplete' in value:
                return 'provisional_coverage'
            if 'out-of-scope articles rejected' in value or 'url blocked by access policy' in value:
                return 'scope_or_policy_filter'
            if 'publication dates remain unverified' in value:
                return 'unknown_publication_dates'
            if 'unsupporteddocument' in value:
                return 'document_format_failure'
            if 'timeout' in value or 'connecterror' in value:
                return 'network_failure'
            if 'http 404' in value:
                return 'missing_endpoint'
            if 'http ' in value or 'cooldown' in value or 'challenge' in value:
                return 'http_or_access_failure'
            if 'budget' in value or 'resourcelimit' in value:
                return 'resource_budget'
            return 'other'
        report.diagnostic_counts.update(Counter(category(message) for message in report.errors))
        report.coverage_status = (
            "reference_audit_passed" if result.audit is not None and result.audit.usable
            and result.audit.passed and not discovery.truncated and not access_failure
            and not client.resource_limited and not report.errors
            else "unverified"
        )
        report.incomplete = bool(
            discovery.truncated or not policy.allowed
            or access_failure or report.errors or client.resource_limited
        )
        if client.resource_limited:
            report.status = "resource_limit"
        elif client.challenge_blocked(target) or "access challenge" in error_text or any(client.challenge_blocked(url) for url in configured_roots):
            report.status = "access_challenge"
        elif client.rate_limited(target) or 429 in source_statuses or any(client.rate_limited(url) for url in configured_roots):
            report.status = "rate_limited"
        elif client.denied_burst(target) or client.access_denial_seen or source_statuses & {401, 403}:
            report.status = "access_denied"
        elif client.server_failure_seen:
            report.status = "server_unavailable"
            report.incomplete = True
        elif policy.federation_failed:
            report.status = "authorized_source_unavailable"
        elif not policy.allowed or (not report.confirmed and not discovery.observations
                and "homepage blocked by robots.txt" in error_text):
            report.status = "robots_unavailable_or_restricted"
        elif "dns" in error_text or "connecterror" in error_text:
            report.status = "dns_or_connection_failure"
        elif "timeout" in error_text:
            report.status = "timeout"
        elif discovery.pagination_incomplete:
            report.status = "pagination_incomplete"
        elif discovery.truncated:
            report.status = "source_limit"
        elif report.errors:
            report.status = ("provisional_results" if report.confirmed and set(report.diagnostic_counts) <=
                {"provisional_coverage", "scope_or_policy_filter", "unknown_publication_dates"} else "extraction_failure")
        elif not report.confirmed and any(article.published_at is None for article in report.articles):
            report.status = "unknown_dates"
        elif not report.confirmed:
            report.status = "no_recent_observed"

        from fats_news.brain.temporal import observed_window_support
        report.window_supported = (not report.incomplete
            and observed_window_support(discovery,checked_at,hours))

        if previous is not None:

            metrics.skipped_sources = len(
                {
                    source.url
                    for source in previous.sources
                }
                - set(discovery.executed_urls)
            )

        # Brain update: exactly once per user scan.
        brain_started = time.perf_counter()

        duration_so_far = (
            time.perf_counter() - started
        ) * 1000

        if client.rate_limited(target):
            result.reasons.append("host_rate_limited")
            retry_after = int(client.cooldown_remaining(target) + 0.999)
            report.errors.append(
                f"Host cooldown active; coverage is incomplete; retry after {retry_after}s"
            )
            if previous is not None:
                report.mode = ScanMode.RECOVERY

        if client.denied_burst(target):
            result.reasons.append("access_denied_burst")
            report.errors.append("Repeated HTTP 403; access stopped; coverage is incomplete")
            if previous is not None:
                report.mode = ScanMode.RECOVERY

        if client.challenge_blocked(target):
            result.reasons.append("access_challenge")
            report.errors.append("Access challenge; coverage is incomplete")
            if previous is not None:
                report.mode = ScanMode.RECOVERY

        # A deliberately bounded initial inventory is not the same as an
        # exhausted shared safety budget. Retain a useful observed strategy,
        # without claiming coverage, rather than making every run COLD.
        provisional_initial = (
            previous is None and discovery.truncated
            and not discovery.pagination_incomplete
            and not client.resource_limited
            and policy.allowed
        )
        if (not no_learn and not force_cold and not access_failure
            and not client.resource_limited and not client.server_failure_seen
            and (not discovery.truncated or provisional_initial)
            and not client.access_blocked(target)):


            try:

                has_observations = bool(
                    discovery.observations
                )

                if has_observations:

                    if (
                        previous is not None
                        and report.mode == ScanMode.RECOVERY
                    ):

                        repaired = recover_strategy(
                            previous,

                            discovery,

                            checked_at=checked_at,

                            hours=hours,

                            duration_ms=duration_so_far,
                        )

                        updated = repaired.profile

                        result.reasons.extend(
                            repaired.reasons
                        )

                    else:

                        updated = learn_strategy(
                            previous,

                            target,

                            discovery,

                            checked_at=checked_at,

                            hours=hours,

                            duration_ms=duration_so_far,
                        )

                    # Replace inventory fingerprint only
                    # after a successful wider discovery.
                    if (
                        reference is not None

                        and not reference.truncated

                        and not reference.errors
                    ):

                        updated = replace(
                            updated,

                            inventory_signature=(
                                inventory_signature(
                                    reference
                                )
                            ),
                        )

                    if (
                        policy.allowed
                        and any(
                            item.success
                            for item in discovery.observations
                        )
                    ):

                        updated = replace(
                            updated,
                            publication_timezone=publication_zone,
                            publication_calendar=publication_calendar,
                        )

                    same_strategy = (
                        previous is not None

                        and not publication_changed and not federation_changed
                        and strategy_signature(previous)
                        == strategy_signature(updated)
                    )

                    if previous is not None and not same_strategy:

                        updated = replace(
                            updated,

                            coverage_estimate=None,

                            audit_window_hours=None,

                            last_audit_at=None,

                            confidence=0.0,
                        )

                    if result.audit is not None and same_strategy:

                        updated = apply_coverage_audit(
                            updated,
                            result.audit,
                        )

                    # Do not persist a completely useless
                    # initial profile after network failures.
                    useful_initial = bool(updated.primary_sources and report.confirmed)
                    if provisional_initial and useful_initial:
                        result.reasons.append("provisional_strategy_learned")

                    if previous is not None or useful_initial:

                        pattern_profile = learn_url_patterns(
                            updated,
                            report.confirmed,
                        )

                        try:
                            encode_profile(pattern_profile)

                        except ProfileLimitExceeded:

                            result.reasons.append(
                                "url_pattern_memory_limit"
                            )

                        else:
                            updated = pattern_profile

                        result.profile = self.brain.save(
                            updated,

                            now=checked_at,
                        )

                        result.brain_saved = True
                        if (
                            policy.allowed
                            and (
                                requested_target != target
                                or cached_alias is not None
                            )
                            and cached_alias != target
                        ):

                            self.brain.remember_alias(
                                requested_target,
                                target,
                                now=checked_at,
                            )

            except (
                BrainError,
                sqlite3.Error,
                ValueError,
            ) as exc:

                # Return live results even if strategy
                # persistence fails.
                report.errors.append(
                    f"Brain update: "
                    f"{type(exc).__name__}: {exc}"
                )

        metrics.brain_duration_ms += (
            time.perf_counter() - brain_started
        ) * 1000

        metrics.duration_ms = (
            time.perf_counter() - started
        ) * 1000

        result.reasons = list(
            dict.fromkeys(result.reasons)
        )

        return result
