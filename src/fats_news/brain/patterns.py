import re

from collections import defaultdict
from dataclasses import replace
from urllib.parse import urlsplit, unquote

from fats_news.brain.models import (
    MAX_URL_PATTERNS,
    SiteProfile,
    URLPattern,
)

from fats_news.brain.store import site_key

from fats_news.core.models import (
    Article,
    DateStatus,
)


MIN_PATTERN_SUPPORT = 3
MAX_PATH_DEPTH = 8

SEGMENT_RE = re.compile(r"[\w-]+", re.UNICODE)

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}"
)

ARTICLE_SUFFIXES = (
    ".html",
    ".htm",
    ".php",
)


def path_segments(
    url: str,
    origin: str,
) -> tuple[str, ...] | None:

    try:

        if site_key(url) != site_key(origin):
            return None

        parsed = urlsplit(url)

    except ValueError:

        return None

    # Query-based article routing requires a separate
    # parameter-aware strategy.
    if parsed.query:
        return None

    segments = tuple(
        unquote(part)
        for part in parsed.path.split("/")
        if part
    )

    if not segments:
        return None

    if len(segments) > MAX_PATH_DEPTH:
        return None

    if any(
        len(part) > 512
        or "/" in part
        or "\\" in part
        or part in (".", "..")
        for part in segments
    ):
        return None

    return segments


def leaf_kind(value: str) -> str | None:

    if UUID_RE.fullmatch(value):
        return ":uuid"

    if value.isascii() and value.isdigit():
        return ":numeric_id"

    for suffix in ARTICLE_SUFFIXES:

        if value.lower().endswith(suffix):

            stem = value[:-len(suffix)]

            if stem and SEGMENT_RE.fullmatch(stem):
                return ":article_file"

            return None

    if SEGMENT_RE.fullmatch(value):
        return ":slug"

    return None


def make_pattern(
    url: str,
    origin: str,
) -> tuple[str, ...] | None:

    segments = path_segments(url, origin)

    if segments is None:
        return None

    leaf = leaf_kind(segments[-1])

    if leaf is None:
        return None

    prefix = segments[:-1]

    tokens = []

    index = 0

    while index < len(prefix):

        segment = prefix[index]

        # Detect year/month/day archive structures.
        if (
            index + 2 < len(prefix)

            and re.fullmatch(
                r"(?:19|20)\d{2}",
                prefix[index],
            )

            and re.fullmatch(
                r"(?:0?[1-9]|1[0-2])",
                prefix[index + 1],
            )

            and re.fullmatch(
                r"(?:0?[1-9]|[12]\d|3[01])",
                prefix[index + 2],
            )
        ):

            tokens.extend(
                (":year", ":month", ":day")
            )

            index += 3

            continue

        if segment.isascii() and segment.isdigit():

            tokens.append(":number")

        elif (
            len(segment) <= 48
            and SEGMENT_RE.fullmatch(segment)
        ):

            # Only reusable prefix segments are retained.
            # The article leaf is never stored literally.
            tokens.append("=" + segment)

        else:

            return None

        index += 1

    tokens.append(leaf)

    return tuple(tokens)


def learn_url_patterns(
    profile: SiteProfile,
    articles: list[Article],
    *,
    min_support: int = MIN_PATTERN_SUPPORT,
) -> SiteProfile:
    """
    Learn reusable URL structures from confirmed articles.

    The temporary URL sets are never persisted.
    """

    if min_support < 2:
        raise ValueError("Minimum support must be at least two")

    samples = defaultdict(set)
    leaves = defaultdict(set)

    for article in articles:

        if article.date_status != DateStatus.CONFIRMED:
            continue

        if article.published_at is None:
            continue

        pattern = make_pattern(
            article.url,
            profile.site_url,
        )

        if pattern is None:
            continue

        segments = path_segments(
            article.url,
            profile.site_url,
        )

        # Ignore duplicate article URLs.
        samples[pattern].add(segments)

        # A pattern must be supported by multiple
        # distinct article leaf values.
        leaves[pattern].add(segments[-1])

    known = {
        pattern.segments: pattern
        for pattern in profile.url_patterns
    }

    for segments, urls in samples.items():

        if len(leaves[segments]) < min_support:
            continue

        support = len(urls)

        previous = known.get(segments)

        known[segments] = URLPattern(
            segments=segments,

            observations=(
                previous.observations + 1
                if previous is not None
                else 1
            ),

            support=support,
        )

    # Bounded memory, without scan-history accumulation.
    ordered = sorted(
        known.values(),

        key=lambda pattern: (
            -pattern.observations,
            -pattern.support,
            pattern.segments,
        ),
    )

    return replace(
        profile,
        url_patterns=tuple(
            ordered[:MAX_URL_PATTERNS]
        ),
    )


def match_token(
    token: str,
    value: str,
) -> bool:

    if token.startswith("="):
        return token[1:] == value

    if token in (":number", ":numeric_id"):

        return value.isascii() and value.isdigit()

    if token == ":year":

        return bool(
            re.fullmatch(
                r"(?:19|20)\d{2}",
                value,
            )
        )

    if token == ":month":

        return bool(
            re.fullmatch(
                r"(?:0?[1-9]|1[0-2])",
                value,
            )
        )

    if token == ":day":

        return bool(
            re.fullmatch(
                r"(?:0?[1-9]|[12]\d|3[01])",
                value,
            )
        )

    return leaf_kind(value) == token


def match_url_patterns(
    profile: SiteProfile,
    url: str,
) -> tuple[URLPattern, ...]:

    segments = path_segments(
        url,
        profile.site_url,
    )

    if segments is None:
        return ()

    matches = []

    for pattern in profile.url_patterns:

        if len(pattern.segments) != len(segments):
            continue

        if all(
            match_token(token, value)

            for token, value in zip(
                pattern.segments,
                segments,
            )
        ):

            matches.append(pattern)

    return tuple(matches)


def article_candidate_score(
    profile: SiteProfile,
    url: str,
) -> float:
    """
    Ranking heuristic, not an article probability.

    Positive structural evidence does not establish
    publication date or article identity.
    """

    matches = match_url_patterns(
        profile,
        url,
    )

    if not matches:
        return 0.0

    return max(
        (
            1
            + sum(
                token.startswith("=")
                for token in pattern.segments
            )
        )
        * min(pattern.support, 100)
        * min(pattern.observations, 10)

        for pattern in matches
    )
