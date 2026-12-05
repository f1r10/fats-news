from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from fats_news.core.models import SourceKind


STRATEGY_VERSION = 1

MAX_URL_PATTERNS = 128

MAX_STRATEGY_SOURCES = 1024

MAX_PROFILE_BYTES = 10 * 1024 * 1024


class PlanRole(StrEnum):

    PRIMARY = "primary"
    FALLBACK = "fallback"
    INVENTORY = "inventory"
    EXPLORATION = "exploration"


@dataclass(slots=True, frozen=True)
class SourcePlan:
    """
    Compact reusable source strategy.

    Contains extraction instructions and aggregate statistics,
    never historical article content.
    """

    url: str

    kind: SourceKind

    parser_id: str

    parser_version: int = 1

    role: PlanRole = PlanRole.PRIMARY

    structure_signature: str = ""

    priority: int = 100

    # Aggregate learning statistics.
    observations: int = 0

    success_rate: float = 0.0

    mean_latency_ms: float = 0.0

    mean_unique_yield: float = 0.0

    date_quality: float = 0.0

    # Observed coverage, not guaranteed coverage.
    observed_window_hours: float = 0.0

    # Compact source graph information.
    parent_url: str | None = None

    relation: str | None = None

    # Observed languages, categories or source partitions.
    coverage_groups: tuple[str, ...] = ()

    # Observed overlap with other selected sources.
    # None means overlap has not been measured.
    mean_overlap_ratio: float | None = None

    # Reusable pagination strategy identifier.
    pagination_mode: str | None = None

    # Persistent adaptive learning counters.
    consecutive_failures: int = 0

    structure_mismatches: int = 0


@dataclass(slots=True, frozen=True)
class URLPattern:

    segments: tuple[str, ...]

    observations: int = 1

    support: int = 0

    @property
    def template(self) -> str:

        return "/" + "/".join(
            segment[1:]
            if segment.startswith("=")
            else "{" + segment[1:] + "}"

            for segment in self.segments
        )


@dataclass(slots=True, frozen=True)
class SiteProfile:
    """
    Persistent site-level execution strategy.

    Strategy lifetime is independent of scan frequency.
    """

    site_url: str

    sources: tuple[SourcePlan, ...] = ()

    strategy_version: int = STRATEGY_VERSION

    revision: int = 0

    scans: int = 0

    successful_scans: int = 0

    confidence: float = 0.0

    mean_duration_ms: float = 0.0

    # Coverage must be measured against a reference audit.
    coverage_estimate: float | None = None

    audit_window_hours: int | None = None

    # Window used when the strategy was compiled.
    # This is not a guarantee of complete coverage.
    learned_window_hours: int | None = None

    inventory_signature: str = ""

    last_validated_at: datetime | None = None

    last_audit_at: datetime | None = None

    # Initial strategy timestamp, not proof of a successful audit.
    last_learned_at: datetime | None = None

    url_patterns: tuple[URLPattern, ...] = ()

    # Explicitly configured publication interpretation.
    # Never inferred solely from site language or country.
    publication_timezone: str | None = None
    publication_calendar: str | None = None
    # Explicit operator-approved structured source roots, rechecked on every scan.
    authorized_source_roots: tuple[str, ...] = ()

    @property
    def primary_sources(self) -> tuple[SourcePlan, ...]:

        return tuple(
            sorted(
                (
                    source
                    for source in self.sources
                    if source.role == PlanRole.PRIMARY
                ),
                key=lambda source: source.priority,
            )
        )

    @property
    def fallback_sources(self) -> tuple[SourcePlan, ...]:

        return tuple(
            sorted(
                (
                    source
                    for source in self.sources
                    if source.role == PlanRole.FALLBACK
                ),
                key=lambda source: source.priority,
            )
        )

    @property
    def inventory_sources(self) -> tuple[SourcePlan, ...]:

        return tuple(
            source
            for source in self.sources
            if source.role == PlanRole.INVENTORY
        )
