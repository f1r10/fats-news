from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class DateStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    UNKNOWN_DATE = "UNKNOWN_DATE"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    FUTURE_DATE = "FUTURE_DATE"


class ScanMode(StrEnum):
    COLD = "COLD"
    FAST = "FAST"
    RECOVERY = "RECOVERY"
    FEEDS = "FEEDS"
    INDEX = "INDEX"
    BROWSER = "BROWSER"


class SourceKind(StrEnum):
    RSS = "rss"
    ATOM = "atom"
    NEWS_SITEMAP = "news_sitemap"
    SITEMAP_INDEX = "sitemap_index"
    URL_SITEMAP = "url_sitemap"
    JSON_API = "json_api"
    HTML_LISTING = "html_listing"
    ARTICLE = "article"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class Article:
    url: str
    title: str | None = None
    published_at: datetime | None = None
    source: str | None = None
    discovery_method: str | None = None
    date_status: DateStatus = DateStatus.UNKNOWN_DATE
    metadata: dict = field(default_factory=dict)


@dataclass(slots=True)
class ScanMetrics:
    http_requests: int = 0
    downloaded_bytes: int = 0
    parsed_documents: int = 0
    discovered_sources: int = 0
    executed_sources: int = 0
    skipped_sources: int = 0
    duration_ms: float = 0.0
    brain_duration_ms: float = 0.0
    parsing_duration_ms: float = 0.0


@dataclass(slots=True)
class DiscoveryReport:
    target_url: str
    checked_at: datetime
    time_window_hours: int

    mode: ScanMode = ScanMode.COLD
    status: str = "complete"
    incomplete: bool = False
    coverage_status: str = "unverified"

    articles: list[Article] = field(default_factory=list)
    discovered_sources: list[str] = field(default_factory=list)
    executed_sources: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    diagnostic_counts: dict[str, int] = field(default_factory=dict)

    metrics: ScanMetrics = field(default_factory=ScanMetrics)
    authorized_source_roots: list[str] = field(default_factory=list)
    external_source_hints: list[str] = field(default_factory=list)
    source_trace: list[dict] = field(default_factory=list)

    # Evidence for the observed sources only, never publisher-wide coverage.
    window_supported: bool | None = None

    @property
    def observation_outcome(self) -> str:
        if self.confirmed:
            return "news_found"
        if (self.window_supported is True and not self.incomplete
                and self.status in ("complete", "no_recent_observed")
                and not self.counts["UNKNOWN_DATE"] and not self.counts["FUTURE_DATE"]):
            return "no_recent_observed"
        return "unknown_incomplete"

    @property
    def observation_reasons(self) -> list[str]:
        reasons = []
        if self.status not in ("complete", "learned_results", "feed_results", "no_recent_observed"):
            reasons.append(self.status)
        if self.window_supported is not True:
            reasons.append("window_support_unverified")
        if self.incomplete:
            reasons.append("incomplete_check")
        if self.counts["UNKNOWN_DATE"]:
            reasons.append("unknown_dates")
        if self.counts["FUTURE_DATE"]:
            reasons.append("future_dates")
        return list(dict.fromkeys(reasons))

    @property
    def confirmed(self) -> list[Article]:
        return [
            article for article in self.articles
            if article.date_status == DateStatus.CONFIRMED
        ]

    @property
    def counts(self) -> dict[str, int]:
        result = {
            status.value: 0
            for status in DateStatus
        }

        for article in self.articles:
            result[article.date_status.value] += 1

        return result
