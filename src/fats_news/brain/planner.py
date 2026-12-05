import math
import os

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fats_news.brain.models import (
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.core.models import ScanMode

from fats_news.brain.temporal import (
    learned_horizon_supports,
)

from fats_news.parsers.registry import PARSER_VERSION


@dataclass(slots=True, frozen=True)
class PlannerConfig:

    # Audit frequency is based on scan count,
    # not the age of the stored strategy.
    audit_interval_scans: int = 20
    audit_interval_days: int = 30

    # Exploration is bounded.
    max_exploration_sources: int = 3

    def __post_init__(self):

        if self.audit_interval_scans < 1:
            raise ValueError("Invalid audit interval")

        if self.audit_interval_days < 1:
            raise ValueError("Invalid audit age")

        if self.max_exploration_sources < 0:
            raise ValueError("Invalid exploration limit")

    @classmethod
    def from_env(cls):

        return cls(
            audit_interval_scans=int(
                os.getenv(
                    "FAST_NEWS_AUDIT_INTERVAL_SCANS",
                    "20",
                )
            ),
            audit_interval_days=int(os.getenv("FAST_NEWS_AUDIT_INTERVAL_DAYS", "30")),

            max_exploration_sources=int(
                os.getenv(
                    "FAST_NEWS_MAX_EXPLORATION_SOURCES",
                    "3",
                )
            ),
        )


@dataclass(slots=True, frozen=True)
class ExecutionPlan:
    """
    Reusable execution decision for one scan.

    The plan contains no historical article data.
    """

    mode: ScanMode

    primary: tuple[SourcePlan, ...] = ()

    inventory: tuple[SourcePlan, ...] = ()

    fallback: tuple[SourcePlan, ...] = ()

    exploration: tuple[SourcePlan, ...] = ()

    run_fallback_immediately: bool = False

    requires_discovery: bool = False

    audit_recommended: bool = False
    broad_audit_required: bool = False
    rolling_inventory_urls: tuple[str, ...] = ()

    coverage_unverified: bool = True

    learned_window_hours: int | None = None

    requested_window_hours: int = 24

    reasons: tuple[str, ...] = ()

    @property
    def primary_urls(self) -> tuple[str, ...]:

        return tuple(
            source.url
            for source in self.primary
        )

    @property
    def inventory_urls(self) -> tuple[str, ...]:

        return tuple(
            source.url
            for source in self.inventory
        )

    @property
    def fallback_urls(self) -> tuple[str, ...]:

        return tuple(
            source.url
            for source in self.fallback
        )

    @property
    def exploration_urls(self) -> tuple[str, ...]:

        return tuple(
            source.url
            for source in self.exploration
        )

    @property
    def initial_urls(self) -> tuple[str, ...]:

        urls = list(self.primary_urls)
        # Even a redundant feed can be necessary to expose inconsistent
        # dates. Keep bounded corroborators active on every warm scan.
        urls.extend(source.url for source in self.fallback
                    if "publication:corroboration" in source.coverage_groups)

        if self.run_fallback_immediately:
            urls.extend(self.fallback_urls)

        return tuple(dict.fromkeys(urls))

    @property
    def estimated_primary_work_ms(self) -> float:
        """
        Aggregate source execution cost.

        This is not a wall-clock prediction:
        sources may execute concurrently.
        """

        return sum(
            source.mean_latency_ms
            for source in self.primary
        )


def source_utility(source: SourcePlan) -> float:
    """
    Estimate marginal verified article yield per second.

    Historical reliability and date quality reduce
    the utility of unreliable sources.
    """

    latency = max(
        source.mean_latency_ms / 1000,
        0.001,
    )

    utility = (
        source.mean_unique_yield
        * source.success_rate
        * source.date_quality
        / latency
    )

    if not math.isfinite(utility):
        return 0.0

    return max(0.0, utility)


def rank_sources(
    sources: tuple[SourcePlan, ...],
) -> tuple[SourcePlan, ...]:

    return tuple(
        sorted(
            sources,
            key=lambda source: (
                -source_utility(source),
                source.priority,
                source.mean_latency_ms,
                source.url,
            ),
        )
    )


def create_execution_plan(
    profile: SiteProfile | None,
    *,
    hours: int = 24,
    now: datetime | None = None,
    config: PlannerConfig | None = None,
    force_audit: bool = False,
) -> ExecutionPlan:

    if hours <= 0:
        raise ValueError("Invalid time window")

    checked_at = now or datetime.now(timezone.utc)

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError(
            "Scan time must be timezone-aware"
        )

    config = config or PlannerConfig.from_env()

    # No previously learned strategy.
    if profile is None:

        return ExecutionPlan(
            mode=ScanMode.COLD,
            requires_discovery=True,
            requested_window_hours=hours,
            audit_recommended=force_audit,
            broad_audit_required=force_audit,
            reasons=("unknown_site",),
        )

    primary = rank_sources(
        profile.primary_sources
    )

    fallback = rank_sources(
        profile.fallback_sources
    )

    inventory = rank_sources(
        profile.inventory_sources
    )

    exploration_pool = rank_sources(
        tuple(
            source
            for source in profile.sources
            if source.role == PlanRole.EXPLORATION
        )
    )

    reasons = []

    mode = ScanMode.FAST

    requires_discovery = False

    run_fallback = False

    if not primary:

        mode = ScanMode.RECOVERY

        requires_discovery = True

        run_fallback = True

        reasons.append("no_primary_strategy")

    # Changed parser implementation requires
    # revalidation, not deletion of learned sources.
    incompatible = tuple(
        source
        for source in primary
        if source.parser_version != PARSER_VERSION
    )

    if incompatible:

        mode = ScanMode.RECOVERY

        requires_discovery = True

        run_fallback = True

        reasons.append("parser_version_changed")

    learned_window = profile.learned_window_hours

    wider_window = (
        learned_window is None
        or hours > learned_window
    )

    historical_support = (
        learned_window is not None
        and learned_horizon_supports(profile, hours)
    )

    needs_extension = (
        wider_window and not historical_support
    )

    if wider_window:

        # Alternatives may contain older unique news,
        # even when they were redundant in a 24h scan.
        if fallback or needs_extension:
            run_fallback = True

        if historical_support:

            reasons.append(
                "learned_temporal_horizon_supports_window"
            )

        else:

            reasons.append(
                "requested_window_exceeds_learning"
                if learned_window is not None
                else "learned_window_unknown"
            )

    # An audit is recommended periodically, rather than
    # forcing a complete crawl when a strategy gets older.
    audit_anchor = profile.last_audit_at or profile.last_validated_at or profile.last_learned_at
    audit_overdue = (
        audit_anchor is not None
        and audit_anchor.tzinfo is not None
        and checked_at - audit_anchor >= timedelta(days=config.audit_interval_days)
    )
    broad_audit_required = force_audit or (
        profile.scans > 0 and profile.scans % config.audit_interval_scans == 0
    )
    audit_recommended = broad_audit_required or audit_overdue
    if audit_overdue and not broad_audit_required:
        reasons.append("idle_strategy_revalidation")

    if audit_recommended:
        reasons.append("audit_recommended")

    exploration = ()

    if (
        audit_recommended
        or needs_extension
        or mode == ScanMode.RECOVERY
    ):

        exploration = exploration_pool[
            :config.max_exploration_sources
        ]

    if not inventory:

        reasons.append("no_inventory_source")

    inventory_interval = int(os.getenv(
        "FAST_NEWS_INVENTORY_INTERVAL_SCANS", "5"
    ))

    if inventory_interval < 1:
        raise ValueError("Invalid inventory interval")

    import re
    from urllib.parse import urlsplit
    rolling_parents = {source.parent_url for source in primary + fallback
        if source.parent_url and source.kind.value in {"news_sitemap", "sitemap_index"}
        and set(re.split(r"[^a-z0-9]+", urlsplit(source.parent_url).path.lower()))
            & {"today", "yesterday", "latest", "recent", "current"}}
    rolling_inventory_urls = tuple(source.url for source in inventory if source.url in rolling_parents)

    if (
        mode == ScanMode.FAST
        and len(inventory) >= 3
        and not audit_recommended
        and not requires_discovery
        and not wider_window
        and profile.scans > 0
        and profile.scans % inventory_interval != 0
    ):

        # Small rolling day/latest indexes are not expensive historical
        # inventories. Their child set can change on every calendar rollover.
        inventory = tuple(source for source in inventory if source.url in rolling_parents)
        reasons.append("inventory_check_deferred")
        if inventory:
            reasons.append("rolling_inventory_checked")

    if profile.coverage_estimate is None:

        reasons.append("coverage_not_audited")

    if mode == ScanMode.FAST:

        reasons.append("reuse_learned_strategy")

    # Deliberately no TTL on site profiles.
    # last_validated_at never causes a cold scan.

    return ExecutionPlan(
        mode=mode,

        primary=primary,

        inventory=inventory,

        fallback=fallback,

        exploration=exploration,

        run_fallback_immediately=run_fallback,

        requires_discovery=requires_discovery,

        audit_recommended=audit_recommended,
        broad_audit_required=broad_audit_required,
        rolling_inventory_urls=rolling_inventory_urls,

        # Historical audits cannot guarantee the
        # completeness of the current live scan.
        coverage_unverified=True,

        learned_window_hours=learned_window,

        requested_window_hours=hours,

        reasons=tuple(reasons),
    )
