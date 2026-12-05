import json
import math
import os
import sqlite3

from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fats_news.brain.models import (
    MAX_PROFILE_BYTES,
    MAX_URL_PATTERNS,
    URLPattern,
    MAX_STRATEGY_SOURCES,
    STRATEGY_VERSION,
    PlanRole,
    SiteProfile,
    SourcePlan,
)

from fats_news.core.models import SourceKind


SCHEMA_VERSION = 1

PROJECT_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "brain.sqlite3"


class BrainError(RuntimeError):
    pass


class StrategyConflict(BrainError):
    """Another process has already updated this strategy."""


class ProfileLimitExceeded(BrainError):
    """Strategy profile exceeds the configured memory budget."""


def brain_limits() -> dict[str, int]:
    """Read configurable strategy memory limits."""

    def positive_integer(name: str, default: int) -> int:
        raw = os.getenv(name)

        value = default if raw is None else int(raw)

        if value <= 0:
            raise ValueError(
                f"{name} must be greater than zero"
            )

        return value

    limits = {
        "max_profile_bytes": positive_integer(
            "FAST_NEWS_BRAIN_MAX_PROFILE_BYTES",
            MAX_PROFILE_BYTES,
        ),
        "max_strategy_sources": positive_integer(
            "FAST_NEWS_BRAIN_MAX_SOURCES",
            MAX_STRATEGY_SOURCES,
        ),
    }
    if limits["max_profile_bytes"] > MAX_PROFILE_BYTES:
        raise ValueError("Brain profile limit cannot exceed 10 MiB")
    return limits


def site_key(url: str) -> str:
    """
    Canonical origin identity.

    Different schemes, ports and subdomains remain separate
    until a future verified alias mechanism links them.
    """

    parsed = urlsplit(url)

    scheme = parsed.scheme.lower()

    if scheme not in ("http", "https"):
        raise ValueError("Unsupported site scheme")

    if not parsed.hostname:
        raise ValueError("Site hostname is missing")

    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")

    host = parsed.hostname.lower().rstrip(".")

    if not host:
        raise ValueError("Invalid hostname")

    port = parsed.port

    if ":" in host:
        host = f"[{host}]"

    default_port = (
        443 if scheme == "https" else 80
    )

    if port is not None and port != default_port:
        host = f"{host}:{port}"

    return f"{scheme}://{host}/"


def utc_timestamp(
    value: datetime | None,
) -> str | None:

    if value is None:
        return None

    if (
        value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(
            "Brain timestamps must be timezone-aware"
        )

    return value.astimezone(
        timezone.utc
    ).isoformat()


def validate_ratio(
    name: str,
    value: float,
) -> None:

    if not math.isfinite(value) or not 0 <= value <= 1:

        raise ValueError(
            f"{name} must be between 0 and 1"
        )


def validate_nonnegative(
    name: str,
    value: float,
) -> None:

    if not math.isfinite(value) or value < 0:

        raise ValueError(
            f"{name} must be finite and nonnegative"
        )


def validate_profile(
    profile: SiteProfile,
) -> None:

    from fats_news.core.publication_context import (
        validate_publication_settings,
    )

    validate_publication_settings(
        profile.publication_timezone,
        profile.publication_calendar,
    )

    origin = site_key(profile.site_url)
    from fats_news.discovery.federation import validate_external_roots
    roots = validate_external_roots(origin, profile.authorized_source_roots)
    external_origins = {site_key(url) for url in roots}

    if profile.strategy_version != STRATEGY_VERSION:

        raise ValueError(
            "Unsupported strategy version"
        )

    if profile.revision < 0:

        raise ValueError("Invalid profile revision")

    if profile.scans < 0:

        raise ValueError("Invalid scan count")

    if not (
        0 <= profile.successful_scans <= profile.scans
    ):

        raise ValueError(
            "Invalid successful scan count"
        )

    max_sources = brain_limits()["max_strategy_sources"]

    if len(profile.sources) > max_sources:

        raise ProfileLimitExceeded(
            f"Maximum {max_sources} "
            f"strategy sources per site"
        )

    validate_ratio(
        "confidence",
        profile.confidence,
    )

    validate_nonnegative(
        "mean_duration_ms",
        profile.mean_duration_ms,
    )

    if profile.coverage_estimate is not None:

        validate_ratio(
            "coverage_estimate",
            profile.coverage_estimate,
        )

        if (
            profile.audit_window_hours is None
            or profile.last_audit_at is None
        ):

            raise ValueError(
                "Coverage estimate requires audit context"
            )

    if (
        profile.audit_window_hours is not None
        and profile.audit_window_hours <= 0
    ):

        raise ValueError("Invalid audit window")

    if (
        profile.learned_window_hours is not None
        and profile.learned_window_hours <= 0
    ):
        raise ValueError("Invalid learned window")

    utc_timestamp(profile.last_validated_at)

    utc_timestamp(profile.last_audit_at)
    utc_timestamp(profile.last_learned_at)

    if len(profile.url_patterns) > MAX_URL_PATTERNS:
        raise ProfileLimitExceeded("Too many URL patterns")

    known_patterns = set()

    allowed_tokens = {
        ":uuid",
        ":numeric_id",
        ":number",
        ":slug",
        ":article_file",
        ":year",
        ":month",
        ":day",
    }

    for pattern in profile.url_patterns:

        if not 1 <= len(pattern.segments) <= 8:
            raise ValueError("Invalid URL pattern depth")

        if pattern.observations < 1:
            raise ValueError("Invalid pattern observations")

        if pattern.support < 0:
            raise ValueError("Invalid pattern support")

        if pattern.segments in known_patterns:
            raise ValueError("Duplicate URL pattern")

        known_patterns.add(pattern.segments)

        for token in pattern.segments:

            if token in allowed_tokens:
                continue

            if (
                not token.startswith("=")
                or not 1 < len(token) <= 49
                or "/" in token
                or "?" in token
                or "#" in token
            ):
                raise ValueError("Invalid URL pattern token")

        if pattern.segments[-1] not in {
            ":uuid",
            ":numeric_id",
            ":slug",
            ":article_file",
        }:
            raise ValueError("Invalid article leaf pattern")

    seen = set()

    for source in profile.sources:

        source_origin = site_key(source.url)
        if source_origin != origin and source_origin not in external_origins:

            raise ValueError(
                "Cross-origin strategy source is not allowed"
            )

        if source_origin != origin and source.kind not in {
            SourceKind.RSS, SourceKind.ATOM, SourceKind.JSON_API,
            SourceKind.NEWS_SITEMAP, SourceKind.SITEMAP_INDEX, SourceKind.URL_SITEMAP,
        }:
            raise ValueError("External source must be structured")

        if urlsplit(source.url).fragment:

            raise ValueError(
                "Strategy source must not contain a fragment"
            )

        if source.url in seen:

            raise ValueError(
                f"Duplicate strategy source: {source.url}"
            )

        seen.add(source.url)

        if not isinstance(source.kind, SourceKind):

            raise ValueError("Invalid source kind")

        if not isinstance(source.role, PlanRole):

            raise ValueError("Invalid source role")

        if not source.parser_id.strip():

            raise ValueError("Missing parser identifier")

        if source.parser_version < 1:

            raise ValueError("Invalid parser version")

        if source.priority < 0:

            raise ValueError("Invalid source priority")

        if source.observations < 0:

            raise ValueError("Invalid observation count")

        if source.consecutive_failures < 0:
            raise ValueError("Invalid failure streak")

        if source.structure_mismatches < 0:
            raise ValueError("Invalid structure mismatch count")

        validate_ratio(
            "success_rate",
            source.success_rate,
        )

        validate_ratio(
            "date_quality",
            source.date_quality,
        )

        validate_nonnegative(
            "mean_latency_ms",
            source.mean_latency_ms,
        )

        validate_nonnegative(
            "mean_unique_yield",
            source.mean_unique_yield,
        )

        validate_nonnegative(
            "observed_window_hours",
            source.observed_window_hours,
        )

        if source.parent_url is not None:
            if site_key(source.parent_url) != source_origin:
                raise ValueError(
                    "Cross-origin parent is not allowed"
                )

            if urlsplit(source.parent_url).fragment:
                raise ValueError(
                    "Parent URL must not contain a fragment"
                )

        if source.mean_overlap_ratio is not None:
            validate_ratio(
                "mean_overlap_ratio",
                source.mean_overlap_ratio,
            )

        if not isinstance(source.coverage_groups, tuple):
            raise ValueError(
                "Coverage groups must be a tuple"
            )

        if any(
            not isinstance(group, str) or not group.strip()
            for group in source.coverage_groups
        ):
            raise ValueError(
                "Invalid coverage group"
            )

        if len(set(source.coverage_groups)) != len(
            source.coverage_groups
        ):
            raise ValueError(
                "Duplicate coverage groups"
            )

        for name, value in (
            ("relation", source.relation),
            ("pagination_mode", source.pagination_mode),
        ):
            if value is not None and (
                not isinstance(value, str)
                or not value.strip()
            ):
                raise ValueError(f"Invalid {name}")


def encode_profile(
    profile: SiteProfile,
) -> str:

    validate_profile(profile)

    payload = asdict(profile)

    # Revision is stored as a separate SQL column.
    payload.pop("revision")

    payload["last_validated_at"] = utc_timestamp(
        profile.last_validated_at
    )

    payload["last_audit_at"] = utc_timestamp(
        profile.last_audit_at
    )

    payload["last_learned_at"] = utc_timestamp(profile.last_learned_at)

    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )

    max_bytes = brain_limits()["max_profile_bytes"]

    if len(encoded.encode("utf-8")) > max_bytes:

        raise ProfileLimitExceeded(
            f"Maximum profile size: "
            f"{max_bytes} bytes"
        )

    return encoded


def decode_profile(
    encoded: str,
    revision: int,
) -> SiteProfile:

    max_bytes = brain_limits()["max_profile_bytes"]

    if len(encoded.encode("utf-8")) > max_bytes:

        raise ProfileLimitExceeded(
            "Stored strategy exceeds profile limit"
        )

    payload = json.loads(encoded)

    sources = []

    for item in payload.pop("sources"):

        item["kind"] = SourceKind(
            item["kind"]
        )

        item["role"] = PlanRole(
            item["role"]
        )

        item["coverage_groups"] = tuple(
            item.get("coverage_groups", ())
        )

        sources.append(
            SourcePlan(**item)
        )

    for field_name in (
        "last_validated_at",
        "last_audit_at",
        "last_learned_at",
    ):

        value = payload.get(field_name)

        if value is not None:

            payload[field_name] = (
                datetime.fromisoformat(value)
            )

    patterns = tuple(
        URLPattern(
            segments=tuple(item["segments"]),
            observations=item["observations"],
            support=item["support"],
        )

        for item in payload.pop("url_patterns", ())
    )

    payload["authorized_source_roots"] = tuple(payload.get("authorized_source_roots", ()))
    profile = SiteProfile(
        **payload,
        url_patterns=patterns,
        sources=tuple(sources),
        revision=revision,
    )

    validate_profile(profile)

    return profile


class BrainStore:
    """
    Persistent bounded strategy memory.

    One current profile per canonical site origin.
    No article database, document cache or scan log.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
    ):

        configured_path = (
            db_path
            or os.getenv("FAST_NEWS_BRAIN_DB")
            or DEFAULT_DB_PATH
        )

        self.db_path = Path(
            configured_path
        ).expanduser().resolve()

        self.db_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        self._initialize()

    def _connect(self) -> sqlite3.Connection:

        connection = sqlite3.connect(
            self.db_path,
            timeout=10.0,
        )

        connection.row_factory = sqlite3.Row

        connection.execute(
            "PRAGMA busy_timeout = 10000"
        )

        connection.execute(
            "PRAGMA foreign_keys = ON"
        )

        return connection

    def _initialize(self) -> None:

        with closing(self._connect()) as con:

            con.execute(
                "PRAGMA journal_mode = WAL"
            )

            with con:

                con.execute(
                    "BEGIN IMMEDIATE"
                )

                version = con.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]

                if version == 0:

                    existing = con.execute(
                        """
                        SELECT name
                        FROM sqlite_master
                        WHERE type = 'table'
                          AND name NOT LIKE 'sqlite_%'
                        """
                    ).fetchall()

                    if existing:

                        raise BrainError(
                            "Existing unversioned database. "
                            "Migration is required."
                        )

                    con.execute(
                        """
                        CREATE TABLE site_profiles (
                            site_key TEXT PRIMARY KEY,

                            revision INTEGER NOT NULL
                                CHECK (revision >= 1),

                            strategy_json TEXT NOT NULL,

                            updated_at TEXT NOT NULL
                        )
                        """
                    )

                    con.execute(
                        f"PRAGMA user_version = "
                        f"{SCHEMA_VERSION}"
                    )

                elif version != SCHEMA_VERSION:

                    raise BrainError(
                        f"Unsupported Brain schema: {version}"
                    )

                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS site_aliases (
                        alias_origin TEXT PRIMARY KEY,

                        canonical_origin TEXT NOT NULL,

                        verified_at TEXT NOT NULL,

                        CHECK (
                            alias_origin != canonical_origin
                        ),

                        FOREIGN KEY (canonical_origin)
                        REFERENCES site_profiles(site_key)
                        ON DELETE CASCADE
                    )
                    """
                )

    def get_browser_strategy(self, url: str) -> dict | None:
        """Optional additive table; old databases need no destructive migration."""
        key = site_key(url)
        with closing(self._connect()) as con:
            exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_strategies'").fetchone()
            if not exists:
                return None
            row = con.execute("SELECT hours,successes FROM browser_strategies WHERE site_key=?", (key,)).fetchone()
            return dict(row) if row else None

    def save_browser_strategy(self, url: str, hours: int) -> None:
        if not 1 <= hours <= 720:
            raise ValueError("Invalid browser strategy window")
        key = site_key(url)
        with closing(self._connect()) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS browser_strategies (site_key TEXT PRIMARY KEY, hours INTEGER NOT NULL, successes INTEGER NOT NULL)")
            con.execute("INSERT INTO browser_strategies VALUES (?,?,1) ON CONFLICT(site_key) DO UPDATE SET hours=MAX(hours,excluded.hours), successes=successes+1", (key,hours))

    def clear_browser_strategy(self, url: str) -> None:
        key = site_key(url)
        with closing(self._connect()) as con, con:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_strategies'").fetchone():
                con.execute("DELETE FROM browser_strategies WHERE site_key=?", (key,))

    def get_alias(
        self,
        site_url: str,
    ) -> str | None:
        """
        Resolve one verified canonical alias.

        No TTL. No recursive alias chains.
        """

        from fats_news.discovery.canonical import (
            canonical_redirect_allowed,
        )

        key = site_key(site_url)

        with closing(self._connect()) as con:

            row = con.execute(
                """
                SELECT canonical_origin
                FROM site_aliases
                WHERE alias_origin = ?
                """,
                (key,),
            ).fetchone()

        if row is None:
            return None

        canonical = row["canonical_origin"]

        if not canonical_redirect_allowed(
            key, canonical
        ):
            raise BrainError(
                "Invalid stored canonical alias"
            )

        return canonical

    def remember_alias(
        self,
        alias_url: str,
        canonical_url: str,
        *,
        now: datetime | None = None,
    ) -> None:
        """
        Persist an alias previously verified by
        the canonical resolution layer.
        """

        from fats_news.discovery.canonical import (
            canonical_redirect_allowed,
        )

        if not canonical_redirect_allowed(
            alias_url, canonical_url
        ):
            raise ValueError("Unsafe canonical alias")

        alias = site_key(alias_url)

        canonical = site_key(canonical_url)

        verified_at = utc_timestamp(
            now or datetime.now(timezone.utc)
        )

        with closing(self._connect()) as con:

            with con:

                con.execute("BEGIN IMMEDIATE")

                existing = con.execute(
                    """
                    SELECT site_key
                    FROM site_profiles
                    WHERE site_key = ?
                    """,
                    (canonical,),
                ).fetchone()

                if existing is None:
                    raise BrainError(
                        "Canonical strategy does not exist"
                    )

                # A verified canonical destination must
                # not itself remain an alias.

                con.execute(
                    """
                    DELETE FROM site_aliases
                    WHERE alias_origin = ?
                    """,
                    (canonical,),
                )

                if alias == canonical:
                    return

                # Invalidate incoming aliases that would
                # otherwise create an indirect chain.
                # Their old profiles remain untouched.

                con.execute(
                    """
                    DELETE FROM site_aliases
                    WHERE canonical_origin = ?
                    """,
                    (alias,),
                )

                con.execute(
                    """
                    INSERT INTO site_aliases (
                        alias_origin,
                        canonical_origin,
                        verified_at
                    )
                    VALUES (?, ?, ?)

                    ON CONFLICT(alias_origin)
                    DO UPDATE SET

                        canonical_origin =
                            excluded.canonical_origin,

                        verified_at =
                            excluded.verified_at
                    """,
                    (
                        alias,
                        canonical,
                        verified_at,
                    ),
                )

    def load(
        self,
        site_url: str,
        *,
        resolve_alias: bool = True,
    ) -> SiteProfile | None:

        key = site_key(site_url)

        if resolve_alias:

            key = self.get_alias(key) or key

        with closing(self._connect()) as con:

            row = con.execute(
                """
                SELECT revision, strategy_json
                FROM site_profiles
                WHERE site_key = ?
                """,
                (key,),
            ).fetchone()

        if row is None:

            return None

        profile = decode_profile(
            row["strategy_json"],
            row["revision"],
        )

        if site_key(profile.site_url) != key:

            raise BrainError(
                "Stored strategy identity mismatch"
            )

        # No TTL or time-based strategy expiration.
        return profile

    def save(
        self,
        profile: SiteProfile,
        *,
        now: datetime | None = None,
    ) -> SiteProfile:

        key = site_key(profile.site_url)

        updated_at = utc_timestamp(
            now or datetime.now(timezone.utc)
        )

        profile = replace(
            profile,
            site_url=key,
        )

        encoded = encode_profile(profile)

        with closing(self._connect()) as con:

            with con:

                con.execute(
                    "BEGIN IMMEDIATE"
                )

                previous = con.execute(
                    """
                    SELECT revision
                    FROM site_profiles
                    WHERE site_key = ?
                    """,
                    (key,),
                ).fetchone()

                current_revision = (
                    previous["revision"]
                    if previous is not None
                    else 0
                )

                if current_revision != profile.revision:

                    raise StrategyConflict(
                        f"Expected revision "
                        f"{profile.revision}, "
                        f"found {current_revision}"
                    )

                new_revision = (
                    current_revision + 1
                )

                con.execute(
                    """
                    INSERT INTO site_profiles (
                        site_key,
                        revision,
                        strategy_json,
                        updated_at
                    )
                    VALUES (?, ?, ?, ?)

                    ON CONFLICT(site_key)
                    DO UPDATE SET
                        revision = excluded.revision,
                        strategy_json = excluded.strategy_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        key,
                        new_revision,
                        encoded,
                        updated_at,
                    ),
                )

        return replace(
            profile,
            revision=new_revision,
        )

    def stats(self) -> dict[str, int]:

        with closing(self._connect()) as con:

            row = con.execute(
                """
                SELECT
                    COUNT(*) AS sites,

                    COALESCE(
                        SUM(
                            LENGTH(
                                CAST(strategy_json AS BLOB)
                            )
                        ),
                        0
                    ) AS profile_bytes

                FROM site_profiles
                """
            ).fetchone()

            version = con.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

        with closing(self._connect()) as con:
            browser_count = con.execute("SELECT COUNT(*) FROM browser_strategies").fetchone()[0] if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_strategies'").fetchone() else 0

        return {
            "schema_version": version,
            "browser_strategy_count": browser_count,
            **brain_limits(),
            "sites": row["sites"],
            "profile_bytes": row["profile_bytes"],
            "database_bytes": (
                self.db_path.stat().st_size
            ),
        }
