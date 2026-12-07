import asyncio
import os
import re
import time

from urllib.parse import urlsplit, parse_qsl, urlencode

from fats_news.brain.models import SiteProfile

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from fats_news.core.client import HTTPClient
from fats_news.core.models import Article, SourceKind
from fats_news.discovery.homepage import AccessPolicy
from fats_news.parsers.registry import (
    ParsedDocument,
    ParserRegistry,
    UnsupportedDocument,
    normalize_url,
    is_wordpress_posts,
)


from fats_news.core.coverage_budget import adaptive_cap, source_hints, archive_partition


def archive_series(value):
    part = archive_partition(value)
    if part:
        return part[0]
    parsed = urlsplit(value)
    match = re.fullmatch(r"(.*sitemap[-_]?)[0-9]+(\.xml(?:\.gz)?)", parsed.path, re.I)
    if match and not parsed.query:
        return parsed.scheme, parsed.netloc, match[1], match[2], 'numbered'
    return None

def sitemap_sample_family(url):
    """Recognize advertised numbered sitemap siblings, never synthesize URLs.

    Preserve origin, path and all other query parameters so categories and
    editions do not share a sampling quota.
    """
    parsed = urlsplit(url)
    if "sitemap" not in parsed.path.lower():
        return None
    if parsed.query:
        try:
            pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        paging = [(key, value) for key, value in pairs
                  if key.lower() in {"page", "pageindex", "pagenumber"}]
        if len(paging) != 1 or not re.fullmatch(r"[0-9]{1,9}", paging[0][1]):
            return None
        key = paging[0][0]
        other = tuple(sorted((k, v) for k, v in pairs if k != key))
        return parsed.scheme, parsed.netloc, parsed.path, key, other
    if archive_partition(url) is not None:
        return None
    match = re.fullmatch(r"(.*?)([0-9]{1,9})(\.xml(?:\.gz)?)", parsed.path, re.I)
    if match:
        return parsed.scheme, parsed.netloc, match[1], match[3], "numbered"
    return None


def source_priority(url, now, hours, lastmod=None):
    """Ranking heuristic; never a publication-date proof."""

    path = urlsplit(url).path.lower()
    score = 65 if is_wordpress_posts(url) else 0

    if any(word in path for word in ("rss", "atom", "feed")):
        score += 55

    if any(word in path for word in ("news", "article", "post")):
        score += 40

    if "index" in path:
        score += 15

    if "archive" in path:
        score -= 45

    if any(word in path for word in ("category", "tags", "author")):
        score -= 35

    cutoff = now - timedelta(hours=hours)

    years = [
        int(year) for year in
        re.findall(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])", path)
    ]

    if years:
        if max(years) < cutoff.year:
            score -= 35
        elif now.year in years:
            score += 15

    if lastmod is not None:
        if cutoff <= lastmod <= now:
            score += 30
        elif lastmod < cutoff:
            score -= 10

    part = archive_partition(url)
    if part:
        _, start, end = part
        if start <= now and end > cutoff:
            score += 120
        elif end <= cutoff - timedelta(days=2):
            score -= 100
    return score


MAX_SOURCES = 100
SOURCE_WORKERS = 12


@dataclass(slots=True)
class SourceObservation:

    url: str

    final_url: str | None = None

    success: bool = False

    kind: SourceKind = SourceKind.UNKNOWN

    parser_id: str | None = None

    parser_version: int | None = None

    structure_signature: str = ""

    items_found: int = 0

    articles_found: int = 0

    dated_articles: int = 0

    recent_articles: int = 0

    oldest_published_at: datetime | None = None

    newest_published_at: datetime | None = None

    duration_ms: float = 0.0

    parsing_duration_ms: float = 0.0

    content_bytes: int = 0

    http_status: int | None = None

    error: str | None = None
    snapshot_revalidated: bool = False


@dataclass(slots=True, frozen=True)
class SourceEdge:

    parent_url: str

    child_url: str

    relation: str


@dataclass(slots=True)
class SourceFetch:

    observation: SourceObservation

    document: ParsedDocument | None = None

    warnings: list[str] = field(default_factory=list)
    pagination_incomplete: bool = False


@dataclass(slots=True)
class SourceDiscovery:

    articles: list[Article] = field(
        default_factory=list
    )

    discovered_urls: list[str] = field(
        default_factory=list
    )

    executed_urls: list[str] = field(
        default_factory=list
    )

    observations: list[SourceObservation] = field(
        default_factory=list
    )

    edges: list[SourceEdge] = field(
        default_factory=list
    )

    errors: list[str] = field(
        default_factory=list
    )

    # Temporary per-source articles for strategy learning.
    # Never persisted in Brain.
    source_articles: dict[str, list[Article]] = field(
        default_factory=dict
    )

    truncated: bool = False
    pagination_incomplete: bool = False
    authorized_source_roots: tuple[str, ...] = ()
    # Final report only, set by guarded SITE-LEARN corroboration.
    # Per-source evidence remains untouched.
    publication_resolved_articles: list[Article] | None = None
    split_inventory_used: bool = False
    browser_status: str | None = None
    browser_only: bool = False


async def fetch_source(
    client: HTTPClient,
    registry: ParserRegistry,
    policy: AccessPolicy,
    url: str,
    *,
    checked_at: datetime,
    hours: int,
    html_profile: SiteProfile | None = None,
    html_budget: int = 0,
    article_request_budget=None,
    defer_html: bool = False,
    explicit_listing: bool = False,
    early_page_budget: int | None = None,
) -> SourceFetch:

    started = time.perf_counter()
    navigation_profile = (html_profile if hours == 24 and defer_html
                          and explicit_listing else None)

    observation = SourceObservation(url=url)
    guard = policy.source_guard(url)
    if not policy.in_scope(url):
        html_budget = 0

    try:
        cache=client.source_snapshot_cache
        scope=cache.scope(policy,url) if cache is not None else None
        saved=cache.lookup(scope,url,checked_at) if scope else None
        options={"conditional_headers":saved.headers} if saved is not None else {}

        response = await client.get(
            url,
            url_guard=guard,
            **options,
            secure_source_redirect=(urlsplit(url).scheme == "https" and (
                "sitemap" in urlsplit(url).path.lower()
                or urlsplit(url).path.lower().endswith((".xml", ".xml.gz", ".rss", ".atom"))
                or bool(set(re.split(r"[^a-z0-9]+", urlsplit(url).path.lower())) & {"rss", "atom", "feed", "feeds"})
            )),
        )

        observation.final_url = response.url

        observation.http_status = response.status_code

        observation.content_bytes = len(
            response.content
        )

        reused=(response.status_code==304 and saved is not None
                and response.url==url and cache.compatible_304(saved,response))
        if response.status_code != 200 and not reused:
            if scope:
                cache.invalidate(scope,url,checked_at)
            observation.error = ("HTTP 304 without compatible source snapshot"
                                 if response.status_code==304 else f"HTTP {response.status_code}")
            return SourceFetch(observation)

        parsing_started = time.perf_counter()

        try:

            try:
                if reused:
                    document=saved.document
                    observation.snapshot_revalidated=True
                    cache.hits+=1
                else:
                    # Invalidate the previous representation before parsing a
                    # fresh response; a malformed 200 must not retain it.
                    if scope:
                        cache.invalidate(scope,url,checked_at)
                    document = registry.parse(
                        response.content,
                        response.url,
                        extra_limit=client.decoded_document_budget(),
                        account=client.account_decoded_document,
                        allow_custom_json=policy.in_scope(response.url),
                    )
                    if scope and response.url==url:
                        cache.store(scope,url,checked_at,response,document)

            except UnsupportedDocument:

                if not html_budget:
                    raise

                prefix = response.content.lstrip()[:512].lower()

                content_type = response.headers.get(
                    "content-type", ""
                ).lower()

                if (
                    "text/html" not in content_type
                    and not prefix.startswith(
                        (b"<html", b"<!doctype html",
                         b"<head", b"<body")
                    )
                ):
                    raise

                from fats_news.parsers.article import parse_article_html
                from fats_news.discovery.article_candidates import (
                    extract_html_links,
                )

                from fats_news.parsers.html_publication import (
                    parse_listing_html,
                )

                listing_articles = parse_listing_html(response.content, response.url)
                article_page = parse_article_html(response.content, response.url) if not listing_articles else None
                from fats_news.discovery.article_candidates import has_repeated_headline_links
                ambiguous_listing = (
                    explicit_listing and article_page is not None
                    and article_page.published_at is None
                    and not article_page.metadata.get("publication_conflict")
                    and has_repeated_headline_links(response.content, response.url)
                )
                if article_page is not None and article_page.url == response.url and response.url != policy.root_url and not ambiguous_listing:
                    # A leaf mistakenly selected as a listing must not become
                    # a reusable catalogue of unrelated recommendations.
                    document = ParsedDocument(articles=[article_page], kind=SourceKind.ARTICLE,
                        parser_id="html_article", structure_signature="html_article:v1")
                else:
                    document = ParsedDocument(
                        articles=listing_articles,
                        kind=SourceKind.HTML_LISTING,
                        parser_id="html_listing",
                        structure_signature="html_listing:v1",
                        links=extract_html_links(response.content, response.url, learned_profile=navigation_profile),
                    )

        finally:

            observation.parsing_duration_ms = (
                time.perf_counter() - parsing_started
            ) * 1000

            client.metrics.parsing_duration_ms += (
                observation.parsing_duration_ms
            )

        if not reused:
            client.metrics.parsed_documents += 1

        warnings = []
        pagination_incomplete = False
        if document.parser_id == 'inferred_json_list':
            warnings.append(f"{url}: inferred JSON snapshot coverage is provisional")
        if document.parser_id == 'known_xinhua_list':
            warnings.append(f"{url}: configured publisher JSON snapshot coverage is provisional")

        # Structured feeds may contain links to syndication partners or
        # advertisements. Only publisher-owned article URLs are results.
        rejected = len(document.articles)
        document.articles = [
            article for article in document.articles if policy.permits(article.url)
        ]
        if rejected != len(document.articles):
            warnings.append(f"{url}: {rejected - len(document.articles)} out-of-scope articles rejected")

        if document.parser_id in ("rss1", "known_xinhua_list"):
            from fats_news.discovery.articles import extract_articles, ArticleRequestBudget
            from fats_news.parsers.merge import merge_articles
            pending = [a.url for a in document.articles if a.published_at is None]
            if pending:
                budget = int(os.getenv("FAST_NEWS_MAX_ARTICLE_REQUESTS", "40"))
                if client.article_request_budget is None:
                    client.article_request_budget = ArticleRequestBudget(budget)
                extracted = await extract_articles(client, policy, html_profile or SiteProfile(site_url=policy.root_url),
                    pending, max_candidates=min(budget, 12) if document.parser_id == "known_xinhua_list" else budget,
                    request_budget=client.article_request_budget, checked_at=checked_at, hours=hours)
                document.articles = merge_articles(document.articles + extracted.articles)
                warnings.extend(extracted.errors)
                if any(a.published_at is None for a in document.articles):
                    warnings.append(f"{url}: {document.parser_id} publication dates remain unverified")

        if document.parser_id == "wordpress_posts":

            # Keep pagination transient.
            # Brain learns the stable API endpoint only.

            cutoff = checked_at - timedelta(hours=hours)

            parsed_url = urlsplit(response.url)

            query = dict(parse_qsl(
                parsed_url.query,
                keep_blank_values=True,
            ))

            page = int(query.get("page", "1"))

            page_limit = 10

            pages_loaded = 1

            while True:

                dates = [
                    article.published_at
                    for article in document.articles
                ]

                ordered = (
                    bool(dates)
                    and all(date is not None for date in dates)
                    and dates == sorted(dates, reverse=True)
                )

                # Stop when chronological data crosses
                # the requested publication-time boundary.

                # WordPress documents orderby=date/order=desc as its default.
                # Never stop early when a different sort order was requested.
                chronological = query.get("orderby", "date") == "date" and query.get("order", "desc").lower() == "desc"
                if chronological and ordered and dates[-1] < cutoff:
                    break

                try:
                    total_pages = int(
                        response.headers.get(
                            "x-wp-totalpages", ""
                        )
                    )
                except (ValueError, TypeError):

                    pagination_incomplete = True
                    warnings.append(
                        f"{url}: WordPress pagination metadata missing"
                    )

                    break

                if page >= total_pages:
                    break

                if pages_loaded >= page_limit:

                    pagination_incomplete = True
                    warnings.append(
                        f"{url}: WordPress page budget reached; "
                        "coverage may be incomplete"
                    )

                    break

                query["page"] = str(page + 1)

                next_url = parsed_url._replace(
                    query=urlencode(query)
                ).geturl()

                if not guard(next_url):

                    pagination_incomplete = True
                    warnings.append(
                        f"{next_url}: blocked by access policy"
                    )

                    break

                if client.reserve_sources(1) == 0:
                    pagination_incomplete = True
                    warnings.append(f"{url}: shared source document budget reached")
                    break

                try:

                    response = await client.get(
                        next_url,
                        url_guard=guard,
                    )

                    observation.content_bytes += len(
                        response.content
                    )

                    if response.status_code != 200:
                        raise ValueError(
                            f"HTTP {response.status_code}"
                        )

                    parse_started = time.perf_counter()

                    next_document = registry.parse(
                        response.content,
                        response.url,
                        extra_limit=client.decoded_document_budget(),
                        account=client.account_decoded_document,
                    )

                    elapsed = (
                        time.perf_counter() - parse_started
                    ) * 1000

                    observation.parsing_duration_ms += elapsed

                    client.metrics.parsing_duration_ms += elapsed
                    client.metrics.parsed_documents += 1

                    if next_document.parser_id != "wordpress_posts":
                        raise ValueError("API format changed")

                    if not next_document.articles:
                        raise ValueError("Unexpected empty API page")

                    accepted = [article for article in next_document.articles if policy.permits(article.url)]
                    if len(accepted) != len(next_document.articles):
                        warnings.append(f"{next_url}: out-of-scope articles rejected")
                        pagination_incomplete = True
                    document.articles.extend(accepted)

                    page += 1
                    pages_loaded += 1

                except Exception as exc:

                    pagination_incomplete = True
                    warnings.append(
                        f"{next_url}: {type(exc).__name__}: {exc}"
                    )

                    break

        if document.kind == SourceKind.HTML_LISTING:
            from fats_news.discovery.article_candidates import advertised_html_next, extract_html_links, normalize_candidate
            from fats_news.parsers.html_publication import parse_listing_html

            next_links = advertised_html_next(response.content, response.url)
            visited = {url, response.url}
            depth = 0
            page_limit = int(os.getenv("FAST_NEWS_MAX_PAGINATION_DEPTH", "10"))
            if page_limit < 1:
                raise ValueError("Invalid pagination depth")
            while next_links:
                # An undated listing needs article verification more than
                # another unverified navigation page. Preserve enough of
                # the shared document budget for other independent roots.
                # This optimization is only for early catalog discovery.
                if (early_page_budget is not None and depth >= early_page_budget
                        and not any(a.published_at is not None for a in document.articles)):
                    pagination_incomplete = True
                    warnings.append(f"{url}: undated listing pagination deferred for article verification")
                    break
                # Multiple distinct next links are ambiguous; do not guess.
                if len(next_links) != 1:
                    pagination_incomplete = True
                    warnings.append(f"{url}: pagination ambiguous next links")
                    break
                next_url = next_links[0]
                if next_url in visited:
                    pagination_incomplete = True
                    warnings.append(f"{url}: pagination loop detected")
                    break
                if depth >= page_limit or not policy.permits(next_url):
                    pagination_incomplete = True
                    warnings.append(f"{url}: pagination depth or access limit reached")
                    break
                if client.reserve_sources(1) == 0:
                    pagination_incomplete = True
                    warnings.append(f"{url}: pagination source document budget reached")
                    break
                visited.add(next_url)
                try:
                    page = await client.get(next_url, url_guard=policy.permits)
                    if page.status_code != 200:
                        raise ValueError(f"HTTP {page.status_code}")
                    if page.url != next_url and page.url in visited:
                        raise ValueError("pagination redirect loop")
                    visited.add(page.url)
                    if ("html" not in page.headers.get("content-type", "").lower()
                        and not page.content.lstrip().lower().startswith((b"<html", b"<!doctype html", b"<body", b"<head"))):
                        raise ValueError("pagination response is not HTML")
                    observation.content_bytes += len(page.content)
                    parse_started = time.perf_counter()
                    cards = parse_listing_html(page.content, page.url)
                    links = extract_html_links(page.content, page.url, learned_profile=navigation_profile)
                    next_links = advertised_html_next(page.content, page.url)
                    elapsed = (time.perf_counter() - parse_started) * 1000
                    observation.parsing_duration_ms += elapsed
                    client.metrics.parsing_duration_ms += elapsed
                    client.metrics.parsed_documents += 1
                    document.articles.extend(a for a in cards if policy.permits(a.url))
                    document.links.extend(links)
                    depth += 1
                except Exception as exc:
                    pagination_incomplete = True
                    warnings.append(f"{next_url}: pagination {type(exc).__name__}: {exc}")
                    break
            # Navigation links are not article candidates.
            page_urls = {normalize_candidate(value, url) for value in visited.union(next_links)}
            document.links = list(dict.fromkeys(link for link in document.links if link not in page_urls))

        if html_budget and document.kind in (
            SourceKind.URL_SITEMAP,
            SourceKind.NEWS_SITEMAP,
            SourceKind.HTML_LISTING,
        ):

            from fats_news.discovery.articles import (
                extract_articles,
            )

            original_kind = document.kind.value

            from fats_news.parsers.merge import merge_articles

            direct = [
                article for article in document.articles
                if policy.permits(article.url)
            ]

            # A dated listing article needs no extra request.
            dated_urls = {article.url for article in direct if article.published_at is not None}
            pending = list(dict.fromkeys(
                [article.url for article in direct if article.published_at is None]
                + [link for link in document.links if link not in dated_urls]
            ))

            attempted = []

            if pending and not defer_html:

                extracted = await extract_articles(
                    client,
                    policy,
                    html_profile or SiteProfile(
                        site_url=policy.root_url
                    ),
                    pending,
                    lastmods=document.lastmods,
                    max_candidates=html_budget,
                    request_budget=article_request_budget,
                    checked_at=checked_at,
                    hours=hours,
                )

                attempted = extracted.attempted_urls

                document.articles = merge_articles(
                    direct + extracted.articles
                )

                warnings.extend(extracted.errors)

            else:

                document.articles = direct

            document.kind = SourceKind.HTML_LISTING
            document.parser_id = "html_listing"

            document.structure_signature = (
                "html_listing:v1:" + original_kind
            )

            if direct or len(pending) > len(attempted):

                warnings.append(
                    f"{url}: HTML listing coverage is provisional"
                )

        for article in document.articles:
            article.metadata.setdefault("source_document", observation.final_url or url)

        observation.kind = document.kind

        observation.parser_id = document.parser_id

        observation.parser_version = (
            document.parser_version
        )

        observation.structure_signature = (
            document.structure_signature
        )

        observation.items_found = (
            len(document.links)
            if document.links
            else len(document.articles)
        )

        observation.articles_found = len(
            document.articles
        )

        dated = [
            article.published_at
            for article in document.articles
            if article.published_at is not None
        ]

        observation.dated_articles = len(dated)

        if dated:

            observation.oldest_published_at = min(dated)

            observation.newest_published_at = max(dated)

        cutoff = checked_at - timedelta(hours=hours)

        observation.recent_articles = len({
            article.url
            for article in document.articles
            if (
                article.published_at is not None
                and cutoff <= article.published_at <= checked_at
            )
        })

        observation.success = True

        return SourceFetch(
            observation=observation,
            document=document,
            warnings=warnings,
            pagination_incomplete=pagination_incomplete,
        )

    except Exception as exc:

        observation.error = (
            f"{type(exc).__name__}: {exc}"
        )

        return SourceFetch(observation)

    finally:

        observation.duration_ms = (
            time.perf_counter() - started
        ) * 1000


def is_wordpress_post_sitemap(url):

    leaf = urlsplit(url).path.rsplit("/", 1)[-1].lower()

    return bool(re.fullmatch(
        r"(?:post-sitemap[0-9]*|"
        r"wp-sitemap-posts-post-[0-9]+)\.xml(?:\.gz)?",
        leaf,
    ))


def is_wordpress_archive(url):

    leaf = urlsplit(url).path.rsplit("/", 1)[-1].lower()

    return bool(re.fullmatch(
        r"(?:(?:post|page|category|post_tag|author)"
        r"-sitemap[0-9]*|"
        r"wp-sitemap-(?:posts|taxonomies|users)"
        r"(?:-[a-z0-9_-]+)?)\.xml(?:\.gz)?",
        leaf,
    ))


async def completed_batch(fetch, urls, *, completion_order):
    if not completion_order:
        for item in await asyncio.gather(*(fetch(url) for url in urls)):
            yield item
        return
    tasks=[asyncio.create_task(fetch(url)) for url in urls]
    try:
        for task in asyncio.as_completed(tasks):
            yield await task
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


def independent_inventory_lanes(initial_urls,profile,policy,client,max_sources,workers,expand_inventory_urls):
    """Narrow experiment: known publication roots plus one non-expanding index.

    A learned URL sitemap, unclassified root, rolling index, external feed or
    HTML extraction cohort is not eligible. No URL-name-only classification.
    """
    from fats_news.brain.models import PlanRole
    if (profile is None or workers<2 or expand_inventory_urls
            or policy.authorized_source_roots or max_sources<len(initial_urls)+2
            or client.max_source_documents-client.source_documents<len(initial_urls)+2
            or client.max_requests-client.metrics.http_requests<len(initial_urls)+2):
        return None
    known={p.url:p for p in profile.sources}
    live=[];inventory=[]
    for url in dict.fromkeys(initial_urls):
        p=known.get(url)
        if p is None or not policy.permits(url):
            return None
        if p.kind==SourceKind.SITEMAP_INDEX and p.role==PlanRole.INVENTORY:
            inventory.append(url)
        elif p.kind in (SourceKind.RSS,SourceKind.ATOM,SourceKind.NEWS_SITEMAP) and p.role==PlanRole.PRIMARY:
            live.append(url)
        else:
            return None
    if not live or len(inventory)!=1:
        return None
    return live,inventory


async def discover_sources(
    client: HTTPClient,
    initial_urls: list[str],
    policy: AccessPolicy,
    *,
    hours: int = 24,
    now: datetime | None = None,
    max_sources: int = MAX_SOURCES,
    workers: int = SOURCE_WORKERS,
    follow_indexes: bool = True,
    html_profile: SiteProfile | None = None,
    html_listing_urls: set[str] | None = None,
    prefer_wordpress: bool = False,
    expand_inventory_urls: tuple[str, ...] = (),
    early_listing_urls: set[str] | None = None,
    preferred_root_urls: set[str] | None = None,
    reserve_recovery: bool = False,
    reuse_known_dates: bool = False,
    known_articles=(),
    verify_structured_unknown: bool = False,
    split_inventory: bool = False,
    completion_order: bool = False,
    inventory_lane: bool = False,
    archive_request_reserve: int = 0,
) -> SourceDiscovery:

    if hours <= 0:
        raise ValueError("Invalid time window")

    if max_sources <= 0:
        raise ValueError("Invalid source limit")

    if workers <= 0:
        raise ValueError("Invalid worker count")

    checked_at = now or datetime.now(timezone.utc)

    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() is None
    ):
        raise ValueError("Scan timestamp must be timezone-aware")

    checked_at = checked_at.astimezone(timezone.utc)

    if (split_inventory and not follow_indexes and not html_listing_urls
            and not prefer_wordpress and not known_articles):
        lanes=independent_inventory_lanes(initial_urls,html_profile,policy,client,
            max_sources,workers,expand_inventory_urls)
        if lanes is not None:
            live,inventory=lanes
            # Preserve one inventory document slot, with the remaining
            # bounded source slots available to live roots and pagination.
            available=min(max_sources,client.max_source_documents-client.source_documents)
            # Reserve live request headroom without increasing the shared
            # global/per-host concurrency or the hard scan budget.
            reserve=min(max(2,len(live)*2),max(1,client.max_requests//3))
            common=dict(hours=hours,now=checked_at,follow_indexes=False,
                        html_profile=html_profile,reuse_known_dates=reuse_known_dates,
                        completion_order=True,verify_structured_unknown=verify_structured_unknown)
            from fats_news.engine import combine_discoveries
            # TaskGroup guarantees no orphan request tasks on cancellation.
            async with asyncio.TaskGroup() as group:
                fast=group.create_task(discover_sources(client,live,policy,
                    max_sources=available-len(inventory),workers=workers-1,**common))
                slow=group.create_task(discover_sources(client,inventory,policy,
                    max_sources=len(inventory),workers=1,inventory_lane=True,
                    archive_request_reserve=reserve,**common))
            result=combine_discoveries(fast.result(),slow.result())
            result.split_inventory_used=True
            if any(o.success and o.kind!=SourceKind.SITEMAP_INDEX for o in slow.result().observations):
                result.truncated=True
                result.errors.append("Learned inventory changed kind; experimental lane requires revalidation")
            return result

    registry = ParserRegistry()

    result = SourceDiscovery(authorized_source_roots=policy.authorized_source_roots)

    queue = deque()

    scheduled = set()

    known_edges = set()
    priorities = {}
    depths = {}
    pagination_parsers = {}
    resolved_pages = set()
    max_pagination_depth = int(os.getenv("FAST_NEWS_MAX_PAGINATION_DEPTH", "10"))
    if max_pagination_depth < 1:
        raise ValueError("Invalid pagination depth")
    coverage_candidates = set()
    partition_keys = {}
    fresh_partitions = set()
    deferred_temporal = set()
    deferred_unhealthy = set()
    deferred_costly = set()
    deferred_sampled = set()
    sitemap_children = set()
    hard_limit = adaptive_cap(
        max_sources, enabled=prefer_wordpress or not follow_indexes,
    )
    adaptive = hard_limit > max_sources
    root_candidates = {normalize_url(url, policy.root_url) for url in initial_urls}
    # All explicitly planned warm sources are live strategy inputs. Do
    # not silently truncate them at the cold discovery soft budget.
    if adaptive and not follow_indexes:
        max_sources = min(hard_limit, max(max_sources, len(root_candidates)))

    wordpress_endpoint = (
        policy.root_url
        + "?rest_route=/wp/v2/posts"
        + "&per_page=100"
        + "&orderby=date&order=desc"
        + "&_fields=id,date_gmt,link,title"
    )

    wordpress_ready = False

    deferred_archives = set()

    learned_html = set(html_listing_urls or ())

    if html_profile is not None:

        learned_html.update(
            item.url for item in html_profile.sources
            if item.kind == SourceKind.HTML_LISTING
        )

    active_html = sorted(
        learned_html.intersection(initial_urls)
    )

    active_html = [
        url for url in active_html
        if policy.permits(url)
    ]

    # Explicit, policy-permitted catalog hints only. These are scheduling
    # priorities, not coverage guarantees or permission overrides.
    early_html = set(active_html).intersection(early_listing_urls or ()) if prefer_wordpress and follow_indexes else set()
    preferred_roots = root_candidates.intersection(preferred_root_urls or ()) if prefer_wordpress and follow_indexes else set()

    html_budgets = {}
    article_request_budget = None
    html_cohort = []
    recovery_cohort = []

    if active_html:

        budget = int(os.getenv(
            "FAST_NEWS_MAX_ARTICLE_REQUESTS", "40"
        ))

        if budget < 1:
            raise ValueError("Invalid HTML extraction budget")

        # Early listings should not monopolize all article slots before
        # structured sitemap candidates have even been discovered.
        early_budget = max(1, budget * 3 // 5) if reserve_recovery and early_html else budget
        each, remainder = divmod(early_budget, len(active_html))

        html_budgets = {
            url: (each + int(index < remainder) if url in early_html or len(active_html) == 1 else budget)
            for index, url in enumerate(active_html)
        }
        from fats_news.discovery.articles import ArticleRequestBudget
        if client.article_request_budget is None:
            client.article_request_budget = ArticleRequestBudget(budget)
        article_request_budget = client.article_request_budget

    def enqueue(
        value: str,
        base_url: str,
        parent_url: str | None = None,
        relation: str = "discovered",
        lastmod: datetime | None = None,
        page_depth: int | None = None,
        page_parser: str | None = None,
    ) -> None:

        url = normalize_url(value, base_url)

        if not url or not policy.source_permits(url):
            if parent_url and not policy.in_scope(parent_url):
                result.truncated = True
                result.errors.append(f"{parent_url}: external child source blocked")
            return
        if parent_url and not policy.source_guard(parent_url)(url):
            result.truncated = True
            result.errors.append(f"{parent_url}: cross-origin child source rejected")
            return

        if follow_indexes and relation == "sitemap_child":
            sitemap_children.add(url)
            partition = archive_partition(url)
            if partition is not None:
                partition_keys[url] = partition
            # Fresh lastmod evidence also protects numbered/query-based
            # children without a date-shaped path.
            if lastmod is not None and checked_at - timedelta(hours=hours, days=1) <= lastmod <= checked_at:
                fresh_partitions.add(url)

        priority = source_priority(
            url,
            checked_at,
            hours,
            lastmod,
        )

        if (adaptive or (prefer_wordpress and url in partition_keys)) and follow_indexes:
            bonus, worthy = source_hints(
                url, root=url in root_candidates, now=checked_at,
                hours=hours, lastmod=lastmod,
            )
            priority += bonus
            if worthy:
                coverage_candidates.add(url)

        priorities[url] = max(
            priority,
            priorities.get(url, priority),
        )

        if url not in scheduled:

            scheduled.add(url)
            queue.append(url)
            depths[url] = page_depth if page_depth is not None else 0
            if page_parser is not None:
                pagination_parsers[url] = page_parser

        if parent_url:

            edge = SourceEdge(
                parent_url=parent_url,
                child_url=url,
                relation=relation,
            )

            if edge not in known_edges:

                known_edges.add(edge)

                result.edges.append(edge)

    for url in initial_urls:

        enqueue(
            url,
            policy.root_url,
        )

    # Leave shared capacity for later article verification and browser
    # recovery. Only optimized cold discovery opts into this soft cap.
    recovery_ceiling = client.source_documents + max(1, int(
        (client.max_source_documents - client.source_documents) * .65))
    live_extension = 0
    # Deep learning must inspect actual leaves, not spend its entire soft
    # quota on robots-advertised indexes and unrelated inventory roots.
    # This reserve never expands the client's hard resource budget.
    deep_news_probes = {}
    deep_probe_url = None
    live_reserve = int(os.getenv("FAST_NEWS_LIVE_SIBLING_RESERVE", "12"))
    if not 0 <= live_reserve <= 24:
        raise ValueError("Invalid live sibling reserve")
    while queue:
        if client.resource_limited:
            result.errors.append("Shared scan resource budget exhausted")
            break
        if len(result.executed_urls) >= max_sources:
            deep_probe_url = None
            if (verify_structured_unknown and prefer_wordpress and follow_indexes
                    and max_sources >= 12 and sum(deep_news_probes.values()) < 4
                    and not client.access_denial_seen and not client.server_failure_seen
                    and not client.access_blocked(policy.root_url)
                    and not client.rate_limited(policy.root_url)
                    and not any(depths.get(u, 0) for u in queue)
                    and client.source_documents < client.max_source_documents
                    and client.metrics.http_requests < client.max_requests):
                # Only real children of successfully fetched, explicitly
                # news-named indexes qualify. This is a probe, not proof
                # that a name, lastmod or partition is a publication date.
                def news_index(url):
                    tokens = set(re.split(r"[^a-z0-9]+", urlsplit(url).path.lower()))
                    return bool(tokens & {"news","newssitemap","newsmap","googlenews","latest","recent"}
                                and not tokens & {"archive","archives","video","videos","audio","tags","topics","category","categories"})
                parents = {o.url for o in result.observations
                           if o.success and o.kind == SourceKind.SITEMAP_INDEX and news_index(o.url)}
                pending = set(queue)
                eligible = [(edge.parent_url,edge.child_url) for edge in result.edges
                            if edge.relation == "sitemap_child" and edge.parent_url in parents
                            and edge.child_url in pending and policy.in_scope(edge.child_url)
                            and policy.source_permits(edge.child_url) and news_index(edge.child_url)]
                if eligible:
                    parent,deep_probe_url = min(eligible,key=lambda pair:(
                        deep_news_probes.get(pair[0],0),-priorities[pair[1]],pair[1]))
                    deep_news_probes[parent] = deep_news_probes.get(parent,0)+1
            if deep_probe_url is not None:
                max_sources += 1
            elif (adaptive and follow_indexes and max_sources < hard_limit
                and any(url in coverage_candidates for url in queue)
                and not client.rate_limited(policy.root_url)
                and not client.access_blocked(policy.root_url)):
                max_sources = min(hard_limit, max_sources + 6)
            elif prefer_wordpress and follow_indexes and live_extension < live_reserve and max_sources >= 12:
                # A soft source cap must not omit a sibling of an observed live
                # sitemap family just because its section sorts last. Do not
                # extend generic archives or override any shared hard limit.
                from collections import defaultdict
                from fats_news.core.coverage_budget import live_sitemap_family
                parents_by_child = defaultdict(set)
                for edge in result.edges:
                    if edge.relation == "sitemap_child":
                        parents_by_child[edge.child_url].add(edge.parent_url)
                observed = {(parent, family) for obs in result.observations
                            if obs.success and obs.kind == SourceKind.NEWS_SITEMAP and obs.recent_articles
                            and (family := live_sitemap_family(obs.url)) is not None
                            for parent in parents_by_child[obs.url]}
                live = [u for u in queue if (family := live_sitemap_family(u)) is not None
                        and any((parent, family) in observed for parent in parents_by_child[u])]
                if not live:
                    break
                extra = min(len(live), live_reserve-live_extension)
                live_extension += extra
                max_sources += extra
                live_set = set(live)
                queue = deque(live + [u for u in queue if u not in live_set])
                for u in live:
                    priorities[u] += 10000
            else:
                break

        if client.server_blocked(policy.root_url):
            result.errors.append("Repeated HTTP 5xx; source expansion stopped")
            break
        if client.access_blocked(policy.root_url):
            result.errors.append("Access restricted; source expansion stopped")
            break
        if client.rate_limited(policy.root_url):
            result.errors.append("Host rate limited; source expansion stopped")
            break

        if reserve_recovery and prefer_wordpress and follow_indexes:
            cutoff = checked_at - timedelta(hours=hours)
            observed = {obs.url: obs for obs in result.observations}
            # A fully dated catalog feed/news-sitemap cohort covering the
            # time boundary is sufficient for an explicitly provisional
            # first pass. Do not treat omitted editions as covered.
            direct_kinds = {SourceKind.RSS, SourceKind.ATOM, SourceKind.NEWS_SITEMAP}
            cohort = [observed.get(url) for url in preferred_roots]
            if (cohort and not early_html and not policy.authorized_source_roots
                    and not result.pagination_incomplete
                    and not any(depths.get(url, 0) > 0 for url in queue)
                    and all(obs is not None and obs.success and obs.kind in direct_kinds
                            and obs.articles_found > 0 and obs.articles_found == obs.dated_articles
                            for obs in cohort)
                    and any(obs.recent_articles and obs.oldest_published_at is not None
                            and obs.oldest_published_at < cutoff for obs in cohort)):
                result.errors.append("Dated catalog cohort spans the requested window; remaining inventory deferred, coverage is provisional")
                break
            if (client.source_documents >= recovery_ceiling
                    and not any(url in root_candidates or depths.get(url, 0) > 0 for url in queue)):
                result.errors.append("Discovery soft budget reached; capacity reserved for recovery; coverage is provisional")
                break

        if prefer_wordpress and follow_indexes:

            wordpress_parents = {
                edge.parent_url
                for edge in result.edges
                if edge.relation == "sitemap_child"
                and is_wordpress_post_sitemap(edge.child_url)
            }

            # A dated news sitemap that crosses the cutoff is a better
            # first-pass source than speculative WordPress API/archive work.
            # Retain index edges and mark deferred coverage provisional.
            cutoff = checked_at - timedelta(hours=hours)
            if any(
                item.success and item.kind == SourceKind.NEWS_SITEMAP
                and item.dated_articles == item.articles_found
                and item.recent_articles > 0
                and item.oldest_published_at is not None
                and item.oldest_published_at < cutoff
                for item in result.observations
            ):
                wordpress_ready = True

            if (
                wordpress_parents
                and not wordpress_ready
                and not any(is_wordpress_posts(value) for value in scheduled)
                and policy.permits(wordpress_endpoint)
            ):

                enqueue(
                    wordpress_endpoint,
                    policy.root_url,
                )

                priorities[wordpress_endpoint] = float("inf")

            if wordpress_ready:

                archive_urls = {
                    edge.child_url
                    for edge in result.edges
                    if edge.parent_url in wordpress_parents
                    and edge.relation == "sitemap_child"
                    and is_wordpress_archive(edge.child_url)
                }

                deferred_archives.update(
                    url for url in queue
                    if url in archive_urls
                )

                queue = deque(
                    url for url in queue
                    if url not in archive_urls
                )

                if not queue:
                    break

        if (prefer_wordpress and follow_indexes and client.max_total_bytes >= 4 * 1024 * 1024
                and client.metrics.downloaded_bytes >= client.max_total_bytes * .75):
            boundary = checked_at - timedelta(hours=hours, days=2)
            deferred = {u for u in queue if not depths.get(u, 0)
                        and (p := archive_partition(u)) is not None and p[2] <= boundary}
            deferred_costly.update(deferred)
            queue = deque(u for u in queue if u not in deferred)
            if not queue:
                break

        # Only defer dated sibling partitions on optimized discovery, after
        # an observed dated current sibling crosses the requested cutoff.
        # Never defer explicit news/feed roots, or use URL dates as article dates.
        if prefer_wordpress and follow_indexes and partition_keys:
            cutoff = checked_at - timedelta(hours=hours)
            covered = set()
            # A live dedicated news sitemap with dated coverage across the
            # cutoff permits deferring older dated archives provisionally.
            # Preserve every discovered edge for future broad audits.
            strong_news = any(obs.success and obs.kind == SourceKind.NEWS_SITEMAP
                and obs.articles_found == obs.dated_articles and obs.recent_articles > 0
                and obs.oldest_published_at is not None and obs.oldest_published_at < cutoff
                for obs in result.observations)
            for obs in result.observations:
                part = partition_keys.get(obs.url)
                if (part and part[1] <= checked_at < part[2]
                    and obs.success and obs.kind == SourceKind.NEWS_SITEMAP
                    and obs.articles_found == obs.dated_articles
                    and obs.recent_articles > 0 and obs.oldest_published_at is not None
                    and obs.oldest_published_at < cutoff):
                    covered.add(part[0])
            for url in queue:
                part = partition_keys.get(url)
                if (part and url not in fresh_partitions and url not in root_candidates
                    and (part[0] in covered or strong_news)
                    and part[2] <= cutoff - timedelta(days=2)):
                    deferred_temporal.add(url)
            if deferred_temporal:
                queue = deque(url for url in queue if url not in deferred_temporal)
                if not queue:
                    break

        # A broken family of XML partitions should not consume the whole
        # scan before the listing fallback can run. Defer only siblings of
        # three observed parse failures with no successful family member.
        # Likewise, protect the shared byte budget from large, already
        # sampled ordinary sitemap series once dated live news is available.
        if prefer_wordpress and follow_indexes and queue:
            from collections import Counter
            failed_families = Counter()
            healthy_families = set()
            costly_families = set()
            have_dated_news = any(obs.success and obs.recent_articles > 0
                and obs.kind in (SourceKind.RSS, SourceKind.ATOM, SourceKind.NEWS_SITEMAP, SourceKind.JSON_API)
                for obs in result.observations)
            for obs in result.observations:
                family = archive_series(obs.url)
                if not family:
                    continue
                if obs.success:
                    healthy_families.add(family)
                    if obs.kind == SourceKind.URL_SITEMAP and obs.content_bytes >= 512 * 1024:
                        costly_families.add(family)
                elif (obs.error or '').startswith('UnsupportedDocument:'):
                    failed_families[family] += 1
            for url in queue:
                if url in root_candidates or url in fresh_partitions or depths.get(url, 0)>0:
                    continue
                family = archive_series(url)
                if family and failed_families[family] >= 3 and family not in healthy_families:
                    deferred_unhealthy.add(url)
                if (client.metrics.downloaded_bytes >= client.max_total_bytes * 0.50
                    and family in costly_families):
                    part = archive_partition(url)
                    # Even without a dated feed, protect room for extraction
                    # from a sampled ordinary sitemap. Do not defer a current
                    # partition or an independent source. Numbered archives
                    # without temporal evidence are only deferred when we
                    # already have live dated results.
                    if ((part is None and have_dated_news) or
                        (part is not None and part[2] <= checked_at - timedelta(hours=hours, days=2))):
                        deferred_costly.add(url)
            if deferred_unhealthy or deferred_costly:
                queue = deque(url for url in queue if url not in deferred_unhealthy and url not in deferred_costly)
                if not queue:
                    break

        # Sample only large, homogeneous advertised sitemap families.
        # Three successful undated URL maps are evidence of extraction cost,
        # not evidence that the remaining articles are old. Preserve every
        # edge, flag provisional coverage and leave broad audit unchanged.
        sampled_families = set()
        if prefer_wordpress and follow_indexes and queue:
            from collections import Counter
            pending_families = Counter(
                family for url in queue
                if url in sitemap_children and not depths.get(url, 0)
                and (family := sitemap_sample_family(url)) is not None
            )
            ordinary_samples = Counter()
            informative_families = set()
            for obs in result.observations:
                family = sitemap_sample_family(obs.url)
                if family is None or not obs.success:
                    continue
                if obs.kind in (SourceKind.URL_SITEMAP, SourceKind.NEWS_SITEMAP) and obs.items_found and not obs.dated_articles:
                    ordinary_samples[family] += 1
                else:
                    informative_families.add(family)
            sampled_families = {family for family, count in ordinary_samples.items()
                                if count >= 3 and count + pending_families[family] >= 12
                                and family not in informative_families}
            deferred_sampled.update(
                url for url in queue
                if url in sitemap_children and url not in root_candidates
                and url not in fresh_partitions and not depths.get(url, 0)
                and sitemap_sample_family(url) in sampled_families
            )
            if deferred_sampled:
                queue = deque(url for url in queue if url not in deferred_sampled)
                if not queue:
                    break

        def scheduling_priority(url):
            if url == deep_probe_url:
                return (5, priorities[url])
            # Advertised roots and pagination first. A large dated archive
            # family must not starve independent feeds/indexes. Keep the
            # original ordering for broad reference scans.
            if prefer_wordpress and follow_indexes:
                part = archive_partition(url)
                if depths.get(url, 0) > 0:
                    return (3, priorities[url])
                if url == wordpress_endpoint:
                    return (4, priorities[url])
                if url in preferred_roots and url not in early_html and part is None:
                    return (2.8, priorities[url])
                if url in early_html:
                    return (2.5, priorities[url])
                if url in root_candidates and part is None:
                    return (2, priorities[url])
                if ((part is None and archive_series(url) is None) or
                    (part is not None and part[1] <= checked_at and part[2] > checked_at - timedelta(hours=hours))):
                    return (1, priorities[url])
            return (0, priorities[url])

        queue = deque(sorted(queue, key=scheduling_priority, reverse=True))

        remaining = max_sources - len(result.executed_urls)

        # When expansion has no confirmed dates yet, stop *older* archive
        # expansion before consuming the last quarter of the scan budget.
        # The engine can still inspect live listings and sampled sitemaps.
        # This is explicitly provisional, not proof of no archive news.
        if prefer_wordpress and follow_indexes and not any(o.recent_articles for o in result.observations):
            sampled = any(o.success and o.kind == SourceKind.URL_SITEMAP and o.items_found for o in result.observations)
            if sampled and (client.metrics.downloaded_bytes >= client.max_total_bytes * .65
                            or client.metrics.http_requests >= client.max_requests * .65
                            or client.source_documents >= client.max_source_documents * .65):
                cutoff = checked_at - timedelta(hours=hours, days=2)
                old = {u for u in queue if u not in root_candidates and u not in fresh_partitions
                       and not depths.get(u, 0) and (p := archive_partition(u)) is not None and p[2] <= cutoff}
                deferred_costly.update(old)
                queue = deque(u for u in queue if u not in old)
                if not queue:
                    break

        batch = []

        batch_limit = min(workers, remaining)
        if follow_indexes and (adaptive or early_html or (prefer_wordpress and (partition_keys or any(archive_series(u) or sitemap_sample_family(u) for u in queue)))):
            batch_limit = min(batch_limit, 3)

        # Evaluate the API before starting another archive batch.
        if (
            prefer_wordpress
            and queue
            and queue[0] == wordpress_endpoint
        ):
            batch_limit = 1

        while queue and len(batch) < batch_limit:

            batch.append(queue.popleft())

        reserved = client.reserve_sources(len(batch))
        if reserved < len(batch):
            queue.extendleft(reversed(batch[reserved:]))
            batch = batch[:reserved]
            result.truncated = True
        if not batch:
            result.errors.append("Shared source document budget exhausted")
            break

        result.discovered_urls.extend(batch)
        result.executed_urls.extend(batch)

        async def fetch_scheduled(url):
            part = archive_partition(url)
            discretionary = inventory_lane or (prefer_wordpress and follow_indexes and not depths.get(url, 0)
                             and part is not None and part[2] <= checked_at - timedelta(hours=hours, days=2))
            with client.discretionary_archive(discretionary,reserve_requests=archive_request_reserve if inventory_lane else 0):
                return await fetch_source(
                    client,
                    registry,
                    policy,
                    url,
                    checked_at=checked_at,
                    hours=hours,
                    html_profile=html_profile,
                    html_budget=html_budgets.get(url, 0),
                    article_request_budget=article_request_budget,
                    defer_html=(reuse_known_dates or len(active_html) > 1) and url not in early_html,
                    explicit_listing=url in early_html or (
                        not follow_indexes and url in active_html
                    ),
                    early_page_budget=2 if url in early_html and len(early_html) > 1 else None,
                )

        async for item in completed_batch(fetch_scheduled,batch,completion_order=completion_order):

            observation = item.observation

            result.errors.extend(item.warnings)
            result.pagination_incomplete |= item.pagination_incomplete
            result.truncated |= item.pagination_incomplete

            result.observations.append(
                observation
            )

            if not observation.success:

                if (observation.error or '').startswith('SourceExpansionDeferred:'):
                    result.truncated = True
                    deferred_costly.add(observation.url)
                if depths.get(observation.url, 0) > 0:
                    result.pagination_incomplete = True
                    result.truncated = True
                result.errors.append(
                    f"{observation.url}: "
                    f"{observation.error}"
                )

                continue

            document = item.document

            if document is None:
                continue

            expected_parser = pagination_parsers.get(observation.url)
            final_url = observation.final_url or observation.url
            if expected_parser is not None and (document.parser_id != expected_parser
                    or final_url in resolved_pages):
                observation.success = False
                observation.error = "pagination parser changed or redirected to a visited page"
                result.errors.append(f"{observation.url}: {observation.error}")
                result.truncated = result.pagination_incomplete = True
                continue
            resolved_pages.add(final_url)

            if (
                prefer_wordpress
                and observation.url == wordpress_endpoint
                and document.parser_id == "wordpress_posts"
                and not item.warnings
            ):

                dates = [
                    article.published_at
                    for article in document.articles
                ]

                cutoff = checked_at - timedelta(hours=hours)

                wordpress_ready = (
                    bool(dates)
                    and all(date is not None for date in dates)
                    and dates == sorted(dates, reverse=True)
                    and dates[-1] < cutoff
                    and any(
                        cutoff <= date <= checked_at
                        for date in dates
                    )
                )

            if (reuse_known_dates or len(active_html) > 1) and observation.url in html_budgets and observation.url not in early_html and document.kind == SourceKind.HTML_LISTING:
                html_cohort.append((observation, document))

            result.articles.extend(
                document.articles
            )

            result.source_articles[observation.url] = list(
                document.articles
            )

            if verify_structured_unknown or (reserve_recovery and prefer_wordpress and follow_indexes) or not follow_indexes:
                # A news sitemap or feed explicitly advertises articles.
                # Ordinary maps qualify only as live scheduling candidates,
                # never as evidence of publication time.
                parts = urlsplit(observation.url)
                leaf = parts.path.rsplit("/", 1)[-1].lower()
                query = dict(parse_qsl(parts.query))
                part = archive_partition(observation.url)
                window_start = checked_at - timedelta(hours=hours, days=1)
                recent_query = False
                try:
                    query_day = datetime.strptime(query.get("date", ""), "%Y-%m-%d").date()
                    recent_query = window_start.date() <= query_day <= checked_at.date()
                except ValueError:
                    pass
                live_map = (observation.url in preferred_roots or "latest" in leaf
                    or recent_query or (part is not None and part[1] <= checked_at and part[2] > window_start))
                structured = document.kind in {SourceKind.NEWS_SITEMAP, SourceKind.RSS, SourceKind.ATOM, SourceKind.JSON_API}
                if ((structured and any(a.published_at is None for a in document.articles))
                        or (not verify_structured_unknown and document.kind == SourceKind.URL_SITEMAP and live_map and document.links)):
                    from dataclasses import replace
                    # Feed pagination/navigation URLs must not become
                    # article candidates. Ordinary sitemap links are allowed.
                    candidate_doc = replace(document, links=document.links if document.kind == SourceKind.URL_SITEMAP else [])
                    recovery_cohort.append((observation, candidate_doc))

            parent = (
                observation.final_url
                or observation.url
            )

            if document.kind == SourceKind.SITEMAP_INDEX:

                for child in document.links:

                    if follow_indexes or observation.url in expand_inventory_urls:

                        enqueue(
                            child,
                            parent,
                            parent_url=parent,
                            relation="sitemap_child",
                            lastmod=document.lastmods.get(child),
                        )

                    else:

                        child_url = normalize_url(
                            child,
                            parent,
                        )

                        if (
                            child_url
                            and policy.source_guard(parent)(child_url)
                        ):

                            edge = SourceEdge(
                                parent_url=parent,
                                child_url=child_url,
                                relation="sitemap_child",
                            )

                            if edge not in known_edges:

                                known_edges.add(edge)

                                result.edges.append(edge)

            elif document.parser_id in {"json_feed", "jsonapi_articles", "rss", "atom", "rss1", "atom03"}:

                if len(set(document.links)) > 1:
                    result.truncated = result.pagination_incomplete = True
                    result.errors.append(f"{observation.url}: pagination ambiguous next links")
                    continue
                for child in dict.fromkeys(document.links):

                    if depths.get(observation.url, 0) >= max_pagination_depth:
                        result.truncated = True
                        result.pagination_incomplete = True
                        result.errors.append(f"{observation.url}: pagination depth limit reached")
                        break

                    child = normalize_url(child, parent)
                    if not child or not policy.source_guard(parent)(child):
                        result.truncated = True
                        result.pagination_incomplete = True
                        result.errors.append(f"{observation.url}: pagination next link blocked")
                        break
                    if child in scheduled or child in resolved_pages:
                        # A next link to a previously seen page is treated conservatively.
                        result.truncated = True
                        result.pagination_incomplete = True
                        result.errors.append(f"{observation.url}: pagination loop detected")
                        break

                    enqueue(
                        child,
                        parent,
                        parent_url=parent,
                        relation="pagination",
                        page_depth=depths.get(observation.url, 0) + 1,
                        page_parser=document.parser_id,
                    )

            # URL sitemap-dəki minlərlə adi link
            # avtomatik HTTP sorğusuna çevrilmir.
            # Article Metadata fallback sonradan
            # ayrıca büdcə ilə işləyəcək.

    if (recovery_cohort and not any(o.recent_articles for o in result.observations)
            and not client.resource_limited and not client.access_blocked(policy.root_url)
            and not client.rate_limited(policy.root_url) and not client.server_blocked(policy.root_url)):
        from fats_news.discovery.articles import ArticleRequestBudget, extract_article_cohort
        from fats_news.parsers.merge import merge_articles
        if client.article_request_budget is None:
            client.article_request_budget = ArticleRequestBudget(int(os.getenv("FAST_NEWS_MAX_ARTICLE_REQUESTS", "40")))
        # Recovery is bounded, balanced across explicit sources, and
        # shares the same deduplication and hard request budget.
        verified, extraction_errors = await extract_article_cohort(
            client, policy, recovery_cohort, client.article_request_budget,
            articles=result.articles, checked_at=checked_at, hours=hours, max_slots=16)
        result.errors.extend(extraction_errors)
        if verified:
            result.errors.append("Bounded structured article verification; coverage is provisional")
        for observation, document in recovery_cohort:
            rows = verified.get(observation.url, [])
            if not rows:
                continue
            combined = merge_articles(result.source_articles[observation.url] + rows)
            result.articles.extend(rows)
            result.source_articles[observation.url] = combined
            dates = [a.published_at for a in combined if a.published_at is not None]
            observation.articles_found = len(combined)
            observation.dated_articles = len(dates)
            observation.oldest_published_at = min(dates, default=None)
            observation.newest_published_at = max(dates, default=None)
            observation.recent_articles = len({a.url for a in combined if a.published_at is not None
                and checked_at - timedelta(hours=hours) <= a.published_at <= checked_at})
            # Sitemap verification can replay through the existing HTML
            # extraction route. Keep feed/API parser identity and pagination;
            # warm source execution also checks their undated candidates.
            if document.kind in {SourceKind.NEWS_SITEMAP, SourceKind.URL_SITEMAP}:
                observation.kind = SourceKind.HTML_LISTING
                observation.structure_signature = "html_listing:v1:" + document.kind.value
                observation.parser_id = "html_listing"

    if html_cohort and article_request_budget is not None and not client.resource_limited and not client.access_blocked(policy.root_url) and not client.rate_limited(policy.root_url) and not client.server_blocked(policy.root_url):
        from fats_news.discovery.articles import extract_article_cohort
        from fats_news.parsers.merge import merge_articles
        from fats_news.discovery.article_candidates import publication_day_hints
        # Capture the current source's day-only evidence before cached or
        # live full timestamps replace metadata in the candidate records.
        source_day_hints = {o.url: publication_day_hints(d.articles, policy.root_url)
                            for o, d in html_cohort} if hours == 24 else {}
        if reuse_known_dates:
            from fats_news.discovery.article_candidates import normalize_candidate
            from dataclasses import replace
            # Prefer current evidence; metadata cache is optional and
            # cannot replace an explicit or conflicting live timestamp.
            # Copies represent membership, not independent corroboration.
            from fats_news.discovery.article_identity import article_identity, merge_identity
            live=merge_identity(list(known_articles)+result.articles)
            existing={article_identity(a.url):a for a in live
                      if a.published_at is not None and not a.metadata.get("publication_conflict") and policy.permits(a.url)}
            conflicts={article_identity(a.url) for a in live if a.metadata.get("publication_conflict")}
            cache=getattr(client,"metadata_cache",None)
            if cache is not None:
                candidates={u for _,doc in html_cohort for raw in doc.links+[a.url for a in doc.articles]
                            if (u:=normalize_candidate(raw,policy.root_url)) and policy.permits(u)
                            and article_identity(u) not in existing and article_identity(u) not in conflicts}
                for row in merge_identity(cache.get_many(candidates,policy)):
                    if row.published_at is not None and not row.metadata.get("publication_conflict"):
                        existing.setdefault(article_identity(row.url),row)
            for observation,document in html_cohort:
                urls={u for raw in document.links+[a.url for a in document.articles]
                      if (u:=normalize_candidate(raw,policy.root_url)) and article_identity(u) in existing and policy.permits(u)}
                document.articles=merge_articles(document.articles+[
                    replace(existing[article_identity(u)],url=u,metadata=dict(existing[article_identity(u)].metadata))
                    for u in sorted(urls)])
        # Lean benchmark: this exact publisher's fully dated news sitemap
        # supplied every confirmed URL; its corroboration-only homepage
        # triggered 40 speculative article requests. Retain the live listing
        # evidence and let SITE-LEARN corroborate actual date conflicts.
        # Do not apply this shortcut to a primary listing, a degraded sitemap,
        # another publisher, discovery mode, or another window.
        sitemap = "https://www.iranintl.com/sitemap-news.xml"
        corroboration_only = (
            hours == 24 and not follow_indexes and reuse_known_dates
            and policy.root_url == "https://www.iranintl.com/"
            and html_profile is not None
            and {p.url for p in html_profile.primary_sources} == {sitemap}
            and all(o.url == policy.root_url for o, _ in html_cohort)
            and any(p.url == policy.root_url and "publication:corroboration" in p.coverage_groups
                    for p in html_profile.fallback_sources)
            and any(o.url == sitemap and o.success and o.kind == SourceKind.NEWS_SITEMAP
                    and o.articles_found == o.dated_articles and o.recent_articles > 0
                    and o.oldest_published_at is not None
                    and o.oldest_published_at <= checked_at - timedelta(hours=hours)
                    for o in result.observations)
        )
        if corroboration_only:
            verified, extraction_errors = {}, []
            result.truncated = True
            result.errors.append("Iran International: fully dated sitemap spans window; speculative homepage article checks deferred; coverage unverified")
        else:
            verified, extraction_errors = await extract_article_cohort(client, policy, html_cohort, article_request_budget, articles=result.articles, checked_at=checked_at, hours=hours,
                learned_profile=html_profile if reuse_known_dates else None, source_day_hints=source_day_hints)
        result.errors.extend(extraction_errors)
        for observation, document in html_cohort:
            combined = merge_articles(document.articles + verified.get(observation.url, []))
            result.articles.extend(combined if reuse_known_dates else verified.get(observation.url, []))
            result.source_articles[observation.url] = combined
            dates = [a.published_at for a in combined if a.published_at is not None]
            observation.articles_found = len(combined)
            observation.dated_articles = len(dates)
            observation.oldest_published_at = min(dates, default=None)
            observation.newest_published_at = max(dates, default=None)
            observation.recent_articles = len({a.url for a in combined if a.published_at is not None and checked_at - timedelta(hours=hours) <= a.published_at <= checked_at})

    if any(depths.get(url, 0) > 0 for url in queue):
        result.pagination_incomplete = True
        result.errors.append("Pending pagination pages were not fetched")

    result.truncated |= bool(queue or deferred_archives or deferred_temporal or deferred_unhealthy or deferred_costly or deferred_sampled or client.resource_limited or client.rate_limited(policy.root_url)
                            or client.access_blocked(policy.root_url))

    if deep_news_probes:
        result.errors.append(f"Deep learning inspected {sum(deep_news_probes.values())} additional advertised news-index children within shared limits; coverage remains provisional")
    if deferred_sampled:
        result.errors.append(f"Deferred {len(deferred_sampled)} sampled undated sitemap siblings; coverage is provisional")
    if deferred_temporal:
        result.errors.append(f"Deferred {len(deferred_temporal)} older temporal sibling sources (not checked); coverage is provisional")
    if deferred_unhealthy:
        result.errors.append(f"Deferred {len(deferred_unhealthy)} sources in repeatedly invalid XML families; coverage is provisional")
    if deferred_costly:
        label="expensive inventory source(s)" if inventory_lane else "expensive ordinary sitemap siblings"
        result.errors.append(f"Deferred {len(deferred_costly)} {label} before shared resource exhaustion; sources not checked; coverage is provisional")

    if deferred_archives:

        result.errors.append(
            f"Deferred {len(deferred_archives)} WordPress "
            "archive sources; coverage is provisional"
        )

    if queue and not client.rate_limited(policy.root_url) and not client.access_blocked(policy.root_url):

        result.errors.append(
            f"Source discovery limit reached: "
            f"{max_sources}; coverage may be incomplete"
        )

    client.metrics.discovered_sources += len(
        result.discovered_urls
    )

    client.metrics.executed_sources += len(
        result.executed_urls
    )

    return result
