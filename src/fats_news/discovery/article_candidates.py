from datetime import datetime, timezone
from urllib.parse import urlsplit, unquote_plus

from fats_news.parsers.html_dom import html_document

from fats_news.brain.models import SiteProfile

from fats_news.brain.patterns import (
    article_candidate_score,
)

from fats_news.brain.store import site_key

from fats_news.parsers.registry import normalize_url


ASSET_SUFFIXES = (
    ".jpg", ".jpeg", ".png", ".gif",
    ".webp", ".svg", ".ico",
    ".css", ".js", ".woff", ".woff2",
    ".pdf", ".zip", ".gz",
    ".mp3", ".mp4", ".xml",
)


def normalize_candidate(value, base_url):
    url = normalize_url(value, base_url)

    if not url:
        return None

    parsed = urlsplit(url)

    query = "&".join(
        part for part in parsed.query.split("&")
        if not unquote_plus(
            part.partition("=")[0]
        ).lower().startswith("utm_")
    )

    return parsed._replace(query=query).geturl()


def is_candidate(url, origin):

    try:

        if site_key(url) != site_key(origin):
            return False

        path = urlsplit(url).path.lower()
        # Observed Tasnim banner redirect endpoints are not news articles.
        if (urlsplit(origin).hostname in ("tasnimnews.ir", "www.tasnimnews.ir")
                and path.startswith("/ads/redirect/")):
            return False

    except ValueError:
        return False

    return bool(
        path.strip("/")
        and not path.startswith("/cdn-cgi/")
        and not path.endswith(ASSET_SUFFIXES)
    )


def extract_html_links(
    body: bytes,
    base_url: str,
    *,
    learned_profile: SiteProfile | None = None,
) -> list[str]:

    if not body.strip():
        return []

    try:

        document = html_document(body)

    except (ValueError, TypeError):

        return []

    result = {}

    for element in document.xpath("//a[@href]"):

        if "next" in element.get("rel", "").lower().split():
            continue

        url = normalize_candidate(element.get("href"), base_url)

        if not url or not is_candidate(url, base_url):
            continue

        ancestors = {
            node.tag for node in element.iterancestors()
            if isinstance(node.tag, str)
        }

        # In a fixed learned replay, pure navigation links without
        # article evidence should not consume the article verification budget.
        # Broad discovery is unchanged. A matching article pattern, a
        # headline/article container, or another non-navigation occurrence
        # keeps the candidate eligible.
        if (learned_profile is not None and learned_profile.url_patterns
                and ancestors & {"nav", "footer", "header"}
                and not ancestors & {"h1", "h2", "h3", "h4", "article"}
                and not element.xpath(".//h1 | .//h2 | .//h3 | .//h4")
                and not article_candidate_score(learned_profile, url)):
            continue

        title = " ".join(element.text_content().split())
        leaf = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]

        score = 0

        if ancestors & {"h1", "h2", "h3", "h4"}:
            score += 10

        if element.xpath(".//h1 | .//h2 | .//h3 | .//h4"):
            score += 10

        if "article" in ancestors:
            score += 8

        if len(title) >= 25:
            score += 4

        if len(leaf) >= 20:
            score += 3

        if leaf.count("-") >= 2:
            score += 3

        if leaf.isdigit():
            score += 3

        if "main" in ancestors:
            score += 6

        if leaf.rsplit(".", 1)[0].isdigit():
            score += 5

        if ancestors & {"aside", "header"}:
            score -= 6

        if ancestors & {"nav", "footer"}:
            score -= 10

        result[url] = max(score, result.get(url, score))

    # Python's stable sort preserves DOM order for equal scores. URL is a
    # final deterministic key if a caller supplies links from another source.
    dom_rank = {url: rank for rank, url in enumerate(result)}
    return sorted(result, key=lambda url: (-result[url], dom_rank[url], url))


def has_repeated_headline_links(body, base_url):
    """Distinguish an explicit listing with misleading og:type metadata.

    Require distinct same-site headline links in the main document, not
    arbitrary nav links. This is scheduling evidence, not article identity.
    """
    try:
        document = html_document(body)
    except (ValueError, TypeError):
        return False
    urls = set()
    for element in document.xpath("//h2//a[@href] | //h3//a[@href] | //h4//a[@href] | //a[@href][.//h2 or .//h3 or .//h4]"):
        if element.xpath("ancestor::nav | ancestor::aside | ancestor::footer | ancestor::header"):
            continue
        url = normalize_candidate(element.get("href"), base_url)
        if url and url != base_url and is_candidate(url, base_url) and len(" ".join(element.text_content().split())) >= 12:
            urls.add(url)
            if len(urls) >= 3:
                return True
    return False


def publication_day_hints(articles, base_url):
    """Explicit day-only publication fields are ranking hints, never dates."""
    from datetime import date
    days = {}
    for article in articles:
        raw = article.metadata.get("publication_raw")
        if (article.published_at is not None or article.metadata.get("publication_conflict")
                or not article.metadata.get("publication_field")
                or not isinstance(raw, str) or len(raw) != 10):
            continue
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            continue
        if day.isoformat() != raw:
            continue
        url = normalize_candidate(article.url, base_url)
        if url:
            days.setdefault(url, set()).add(day)
    return {url: next(iter(values)) for url, values in days.items() if len(values) == 1}


def rank_candidates(
    urls,
    profile: SiteProfile,
    *,
    lastmods=None,
    publication_days=None,
    limit=40,
    checked_at=None,
    hours=24,
) -> list[str]:
    """
    Rank article candidates using learned URL patterns.

    Sitemap lastmod is only a ranking hint.
    Unmatched URLs retain a bounded exploration budget.
    """

    if limit < 1:

        raise ValueError("Invalid candidate budget")

    lastmods = lastmods or {}
    publication_days = publication_days or {}

    candidates = {}

    for value in urls:

        url = normalize_candidate(
            value,
            profile.site_url,
        )

        if url and is_candidate(
            url, profile.site_url
        ):

            candidates.setdefault(url, len(candidates))

    def modification_time(url):

        value = lastmods.get(url)

        if not isinstance(value, datetime):

            return 0.0

        if value.utcoffset() is None:

            return 0.0

        return value.astimezone(
            timezone.utc
        ).timestamp()

    def path_recency(url):
        # Dates embedded in URLs are ONLY candidate ranking signals.
        # Prioritize the requested period; never remove a URL or certify
        # its publication using its path.
        if checked_at is None or checked_at.utcoffset() is None:
            return 0
        import re
        from datetime import date, timedelta
        path = urlsplit(url).path
        matches = list(re.finditer(r"(?<![0-9])((?:19|20)[0-9]{2})/([0-9]{1,2})/([0-9]{1,2})(?![0-9])", path))
        reverse = list(re.finditer(r"/([0-9]{1,2})/([0-9]{1,2})/((?:19|20)[0-9]{2})(?:/|$)", path))
        if len(matches) + len(reverse) != 1:
            return 0
        try:
            if matches:
                year, month, day = map(int, matches[0].groups())
            else:
                day, month, year = map(int, reverse[0].groups())
            stamp = date(year, month, day)
        except ValueError:
            return 0
        today = checked_at.date()
        earliest = (checked_at - timedelta(hours=hours)).date() - timedelta(days=1)
        return 1 if earliest <= stamp <= today + timedelta(days=1) else -1

    def publication_day_recency(url):
        # Prefer candidates whose explicit publication day overlaps the
        # requested window. Unknown timezone/day precision cannot establish
        # inclusion or exclusion, so even old hints remain eligible.
        if hours != 24 or checked_at is None or checked_at.utcoffset() is None:
            return 0
        if profile.publication_calendar not in (None, "gregorian"):
            return 0
        from datetime import timedelta
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        day = publication_days.get(url)
        if day is None:
            return 0
        now = checked_at
        if profile.publication_timezone:
            try:
                now = checked_at.astimezone(ZoneInfo(profile.publication_timezone))
            except (ValueError, ZoneInfoNotFoundError):
                return 0
        cutoff = (checked_at - timedelta(hours=hours)).astimezone(now.tzinfo)
        return 1 if cutoff.date() <= day <= now.date() else -1

    scored = [
        (
            url,

            article_candidate_score(
                profile,
                url,
            ),

            modification_time(url),
            candidates[url],
            path_recency(url),
            publication_day_recency(url),
        )

        for url in candidates
    ]

    matched = sorted(
        (item for item in scored if item[1] > 0),

        key=lambda item: (-item[5], -item[4], -item[2], -item[1], item[3], item[0]),
    )

    unmatched = sorted(
        (item for item in scored if item[1] == 0),

        key=lambda item: (-item[5], -item[4], -item[2], item[3], item[0]),
    )

    def diversified(items, count):
        if count <= 0 or len(items) <= count:
            return items[:max(0, count)]
        # Reserve a small part of the actual candidate budget for distinct
        # repeated URL sections. A path is a scheduling hint, not a date or
        # proof of publisher taxonomy. Preserve the strongest candidates.
        from collections import Counter
        def section(item):
            parts = [p for p in urlsplit(item[0]).path.split('/') if p]
            return parts[0] if len(parts) >= 2 else None
        counts = Counter(section(item) for item in items)
        seen = set()
        selected = []
        quota = max(1, count // 4)
        for item in items:
            key = section(item)
            if key is not None and counts[key] >= 2 and key not in seen:
                selected.append(item)
                seen.add(key)
                if len(selected) >= quota:
                    break
        taken = {item[0] for item in selected}
        selected.extend(item for item in items if item[0] not in taken)
        return selected[:count]

    # Keep approximately 20% of the budget for
    # unknown structures, when alternatives exist.
    reserve = min(
        len(unmatched),
        limit // 5,
    )

    selected = diversified(matched, limit - reserve)

    remaining = limit - len(selected)

    selected.extend(
        diversified(unmatched, remaining)
    )

    remaining = limit - len(selected)

    if remaining > 0:

        already = {item[0] for item in selected}
        selected.extend([item for item in matched if item[0] not in already][:remaining])

    return [
        item[0] for item in selected
    ]


def advertised_html_next(body: bytes, base_url: str) -> list[str]:
    """Only explicit publisher navigation, never guessed page parameters."""
    document = html_document(body)
    return list(dict.fromkeys(
        url for node in document.xpath("//a[@href][@rel] | //link[@href][@rel]")
        if "next" in node.get("rel", "").lower().split()
        and (url := normalize_url(node.get("href"), base_url)) is not None
    ))
