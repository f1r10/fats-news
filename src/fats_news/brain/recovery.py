from dataclasses import dataclass, replace
from datetime import datetime

from fats_news.brain.compiler import (
    DIRECT_SOURCE_KINDS,
    compile_strategy,
)

from fats_news.brain.coverage import (
    CoverageConfig,
    validate_execution,
)

from fats_news.brain.learner import (
    LearningConfig,
    learn_strategy,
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

from fats_news.discovery.sources import SourceDiscovery


@dataclass(slots=True, frozen=True)
class RecoveryResult:

    profile: SiteProfile

    recovered_urls: tuple[str, ...] = ()

    promoted_urls: tuple[str, ...] = ()

    unresolved_urls: tuple[str, ...] = ()

    reasons: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:

        return not self.unresolved_urls and not self.reasons


def same_structure(
    previous: SourcePlan,
    current: SourcePlan,
) -> bool:

    return (
        previous.kind == current.kind

        and previous.parser_id == current.parser_id

        and previous.parser_version == current.parser_version

        and (
            not previous.structure_signature

            or previous.structure_signature
            == current.structure_signature
        )
    )


def validate_candidate(
    site_url: str,
    candidate: SourcePlan,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int,
    config: CoverageConfig,
) -> bool:
    """
    Validate one replacement strategy using live data.

    No previous article content is required.
    """

    if discovery.truncated:
        return False

    if candidate.success_rate != 1.0:
        return False

    if candidate.kind not in DIRECT_SOURCE_KINDS:

        return False

    temporary_profile = SiteProfile(
        site_url=site_url,
        authorized_source_roots=discovery.authorized_source_roots,

        learned_window_hours=hours,

        sources=(
            replace(
                candidate,
                role=PlanRole.PRIMARY,
            ),
        ),
    )

    validation = validate_execution(
        temporary_profile,

        discovery,

        checked_at=checked_at,

        hours=hours,

        config=config,
    )

    return validation.valid


def recover_strategy(
    profile: SiteProfile,
    discovery: SourceDiscovery,
    *,
    checked_at: datetime,
    hours: int = 24,
    duration_ms: float = 0.0,
    coverage_config: CoverageConfig | None = None,
    learning_config: LearningConfig | None = None,
) -> RecoveryResult:
    """
    Repair only validated parts of an existing strategy.

    Never erase learned sources because of a temporary failure.
    Never persist article bodies or historical article URLs.
    Never treat a partial scan as a complete coverage audit.
    """

    coverage_config = (
        coverage_config
        or CoverageConfig.from_env()
    )

    origin = site_key(
        profile.site_url
    )

    fresh = compile_strategy(
        origin,

        discovery,

        checked_at=checked_at,

        hours=hours,

        duration_ms=duration_ms,
    )

    learned = learn_strategy(
        profile,

        origin,

        discovery,

        checked_at=checked_at,

        hours=hours,

        duration_ms=duration_ms,

        config=learning_config,
    )

    fresh_by_url = {
        source.url: source
        for source in fresh.sources
    }

    previous_by_url = {
        source.url: source
        for source in profile.sources
    }

    updated = {
        source.url: source
        for source in learned.sources
    }

    observations = {
        item.url: item
        for item in discovery.observations
    }

    recovered = set()
    promoted = set()
    unresolved = set()
    reasons = []

    # Do not replace a strategy using truncated evidence.
    if discovery.truncated:

        validation = validate_execution(
            profile,
            discovery,
            checked_at=checked_at,
            hours=hours,
            config=coverage_config,
        )

        unresolved.update(validation.failed_sources)
        unresolved.update(validation.missing_sources)
        unresolved.update(validation.changed_sources)

        return RecoveryResult(
            profile=learned,

            unresolved_urls=tuple(
                sorted(unresolved)
            ),

            reasons=("recovery_evidence_truncated",),
        )

    # Avoid mixing statistics from incompatible windows.
    if (
        profile.learned_window_hours is not None

        and profile.learned_window_hours != hours
    ):

        return RecoveryResult(
            profile=learned,

            reasons=("recovery_window_mismatch",),
        )

    # ========================================================
    # 1. Validate and repair existing primary strategies.
    # ========================================================

    for previous in profile.primary_sources:

        observation = observations.get(
            previous.url
        )

        candidate = fresh_by_url.get(
            previous.url
        )

        if (
            observation is None

            or not observation.success

            or candidate is None
        ):

            unresolved.add(previous.url)

            continue

        healthy = validate_candidate(
            origin,
            candidate,
            discovery,
            checked_at=checked_at,
            hours=hours,
            config=coverage_config,
        )

        if not healthy:

            unresolved.add(previous.url)

            continue

        if same_structure(
            previous,
            candidate,
        ):

            if previous.consecutive_failures > 0:

                recovered.add(previous.url)

            continue

        # Parser or structure has changed, but the
        # replacement produced valid live articles.
        current = updated[previous.url]

        updated[previous.url] = replace(
            candidate,

            role=PlanRole.PRIMARY,

            priority=previous.priority,

            observations=current.observations,

            consecutive_failures=0,

            structure_mismatches=(
                current.structure_mismatches
            ),
        )

        recovered.add(previous.url)

    # ========================================================
    # 2. Activate validated alternatives when necessary.
    # ========================================================

    needs_alternative = (
        bool(unresolved)
        or not profile.primary_sources
    )

    if needs_alternative:

        for candidate in fresh.primary_sources:

            previous = previous_by_url.get(
                candidate.url
            )

            if (
                previous is not None

                and previous.role == PlanRole.PRIMARY
            ):

                continue

            if not validate_candidate(
                origin,
                candidate,
                discovery,
                checked_at=checked_at,
                hours=hours,
                config=coverage_config,
            ):

                continue

            current = updated.get(
                candidate.url,
                candidate,
            )

            updated[candidate.url] = replace(
                candidate,

                role=PlanRole.PRIMARY,

                priority=current.priority,

                observations=current.observations,

                consecutive_failures=0,

                structure_mismatches=(
                    current.structure_mismatches
                ),
            )

            promoted.add(candidate.url)

    # ========================================================
    # 3. Preserve unresolved strategies.
    # ========================================================

    # A failed source is deliberately retained.
    # Retirement requires stronger evidence and a coverage audit.

    ordered_sources = tuple(
        sorted(
            updated.values(),

            key=lambda source: (
                source.priority,
                source.url,
            ),
        )
    )

    repaired_profile = replace(
        learned,

        sources=ordered_sources,

        learned_window_hours=(
            profile.learned_window_hours
            or hours
        ),
    )

    if not repaired_profile.primary_sources:

        reasons.append(
            "no_valid_primary_strategy"
        )

    # ========================================================
    # 4. Invalidate outdated coverage measurements when the
    #    actual execution strategy has changed.
    # ========================================================

    def primary_signature(item):

        return {
            (
                source.url,
                source.kind,
                source.parser_id,
                source.parser_version,
                source.structure_signature,
            )

            for source in item.primary_sources
        }

    strategy_changed = (
        primary_signature(profile)
        != primary_signature(repaired_profile)
    )

    if strategy_changed:

        repaired_profile = replace(
            repaired_profile,

            coverage_estimate=None,

            audit_window_hours=None,

            last_audit_at=None,

            last_validated_at=None,

            confidence=0.0,
        )

    final_validation = validate_execution(
        repaired_profile,

        discovery,

        checked_at=checked_at,

        hours=hours,

        config=coverage_config,
    )

    if final_validation.valid:

        repaired_profile = replace(
            repaired_profile,

            last_validated_at=checked_at,
        )

    else:

        reasons.extend(
            final_validation.reasons
        )

        unresolved.update(
            final_validation.failed_sources
        )

        unresolved.update(
            final_validation.missing_sources
        )

        unresolved.update(
            final_validation.changed_sources
        )

    # Enforce configured persistent memory limits.
    encode_profile(repaired_profile)

    return RecoveryResult(
        profile=repaired_profile,

        recovered_urls=tuple(
            sorted(recovered)
        ),

        promoted_urls=tuple(
            sorted(promoted)
        ),

        unresolved_urls=tuple(
            sorted(unresolved)
        ),

        reasons=tuple(
            dict.fromkeys(reasons)
        ),
    )
