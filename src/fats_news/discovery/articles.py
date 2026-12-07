import asyncio
import os
import time

from dataclasses import dataclass, field

from fats_news.brain.models import SiteProfile

from fats_news.core.client import HTTPClient
from fats_news.core.models import Article

from fats_news.discovery.homepage import AccessPolicy

from fats_news.discovery.article_candidates import (
    rank_candidates,
)

from fats_news.parsers.article import (
    parse_article_html,
)


@dataclass(slots=True)
class ArticleExtractionResult:

    articles: list[Article] = field(
        default_factory=list
    )

    attempted_urls: list[str] = field(
        default_factory=list
    )

    errors: list[str] = field(
        default_factory=list
    )

    rejected_documents: int = 0


@dataclass(slots=True)
class ArticleRequestBudget:
    """One scan's article request slots and URL reservations."""
    remaining: int
    seen: set[str] = field(default_factory=set)
    # Transient same-URL page evidence, never persisted to Brain.
    verified: dict[str, Article] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def reserve_ranked(self, urls, profile, lastmods, limit, *, checked_at=None, hours=24):
        # Rank against the actual remaining budget, after removing reserved
        # URLs. Ranking against len(all_urls) silently disabled exploration.
        from fats_news.discovery.article_candidates import normalize_candidate
        async with self.lock:
            available = min(limit, self.remaining)
            if available <= 0:
                return []
            candidates = rank_candidates(
                (url for url in urls if normalize_candidate(url, profile.site_url) not in self.seen),
                profile, lastmods=lastmods, limit=available, checked_at=checked_at, hours=hours)
            self.seen.update(candidates)
            self.remaining -= len(candidates)
            return candidates

    async def reserve(self, urls, limit):
        async with self.lock:
            selected = []
            for url in urls:
                if len(selected) >= limit or self.remaining <= 0:
                    break
                if url in self.seen:
                    continue
                self.seen.add(url)
                self.remaining -= 1
                selected.append(url)
            return selected


async def extract_articles(
    client: HTTPClient,
    policy: AccessPolicy,
    profile: SiteProfile,
    urls,
    *,
    lastmods=None,
    max_candidates: int | None = None,
    workers: int = 6,
    request_budget: ArticleRequestBudget | None = None,
    selected_order: bool = False,
    checked_at=None,
    hours=24,
) -> ArticleExtractionResult:
    """
    Verify a bounded number of article candidates.

    Candidate URLs and article content are transient.
    This module does not write anything to Brain.
    """

    if max_candidates is None:

        max_candidates = int(
            os.getenv(
                "FAST_NEWS_MAX_ARTICLE_REQUESTS",
                "40",
            )
        )

    if max_candidates < 1 or workers < 1:

        raise ValueError(
            "Invalid article extraction limits"
        )

    candidate_urls = list(urls)
    allowed = [url for url in candidate_urls if policy.permits(url)]
    if request_budget is not None and selected_order:
        candidates = await request_budget.reserve(allowed, max_candidates)
    elif request_budget is not None:
        candidates = await request_budget.reserve_ranked(allowed, profile, lastmods, max_candidates, checked_at=checked_at, hours=hours)
    else:
        candidates = rank_candidates(allowed, profile, lastmods=lastmods, limit=max_candidates, checked_at=checked_at, hours=hours)

    result = ArticleExtractionResult()

    semaphore = asyncio.Semaphore(workers)

    async def fetch(url):

        async with semaphore:

            result.attempted_urls.append(url)

            try:

                response = await client.get(
                    url,
                    url_guard=policy.permits,
                )

                if response.status_code != 200:

                    result.errors.append(
                        f"{url}: HTTP {response.status_code}"
                    )

                    return None

                started = time.perf_counter()

                try:

                    article = parse_article_html(
                        response.content,
                        response.url,
                    )

                finally:

                    client.metrics.parsing_duration_ms += (
                        time.perf_counter() - started
                    ) * 1000

                client.metrics.parsed_documents += 1

                if (
                    article is None
                    or not policy.permits(article.url)
                ):

                    result.rejected_documents += 1

                    return None

                article.metadata.setdefault("source_document", response.url)
                cache=getattr(client,"metadata_cache",None)
                if cache is not None:
                    cache.record(url,response,article,policy)
                if request_budget is not None and article.url == url == response.url:
                    request_budget.verified[url] = article
                return article

            except Exception as exc:

                result.errors.append(
                    f"{url}: {type(exc).__name__}: {exc}"
                )

                return None

    articles = await asyncio.gather(
        *(fetch(url) for url in candidates)
    )

    result.articles = [
        article

        for article in articles

        if article is not None
    ]

    return result


async def resolve_publication_conflicts(client, policy, profile, articles, *, checked_at, hours, extra_budget=0, max_checks=10):
    """Bounded same-URL corroboration; never pick a date merely by recency.

    A current article page with a single explicit structured publication
    timestamp can corroborate an already observed candidate. Preserve all
    original evidence; contradictory/third timestamps remain unknown.
    Only the final report is resolved, not source coverage evidence.
    """
    from dataclasses import replace
    from datetime import timedelta
    from fats_news.parsers.dates import parse_publication_date, second_precision_consensus
    from fats_news.parsers.merge import merge_articles

    cutoff = checked_at - timedelta(hours=hours)
    def candidates(article):
        return {stamp for raw in article.metadata.get('publication_candidates', ())
                if (stamp := parse_publication_date(raw)) is not None}

    conflicts = [a for a in articles if a.metadata.get('publication_conflict')
                 and any(cutoff <= d <= checked_at for d in candidates(a))
                 and policy.permits(a.url)]
    if not conflicts or client.rate_limited(policy.root_url) or client.access_blocked(policy.root_url) or client.server_blocked(policy.root_url):
        return articles, []
    # Ambiguities crossing the cutoff are most important, then deterministic URL order.
    conflicts.sort(key=lambda a: (not any(d < cutoff or d > checked_at for d in candidates(a)), a.url))
    if client.article_request_budget is None:
        client.article_request_budget = ArticleRequestBudget(int(os.getenv('FAST_NEWS_MAX_ARTICLE_REQUESTS', '40')))
    request_budget = client.article_request_budget
    checked = {a.url: request_budget.verified[a.url] for a in conflicts if a.url in request_budget.verified}
    # SITE-LEARN may reserve a separate, bounded final verification budget.
    # Do not retry any URL already attempted during listing extraction.
    # Global HTTP/byte/time and policy limits remain on the same client.
    if extra_budget:
        verification_budget=ArticleRequestBudget(
            min(max_checks,request_budget.remaining+extra_budget),
            seen=set(request_budget.seen),verified=dict(request_budget.verified))
    else:
        verification_budget=request_budget
    budget=min(max_checks,verification_budget.remaining)
    pending = [a.url for a in conflicts if a.url not in checked and a.url not in verification_budget.seen]
    errors = []
    if budget > 0 and pending:
        extracted = await extract_articles(client, policy, profile, pending,
                                           max_candidates=budget, request_budget=verification_budget,
                                           selected_order=bool(extra_budget))
        checked.update({a.url: a for a in extracted.articles if a.url in extracted.attempted_urls
                        and a.metadata.get('source_document') == a.url})
        errors = extracted.errors
    resolved = []
    strong = {'jsonld:datePublished','og:article:published_time','microdata:datePublished'}
    for article in articles:
        verified = checked.get(article.url)
        if not article.metadata.get('publication_conflict') or verified is None:
            resolved.append(article)
            continue
        combined = merge_articles([article, verified])[0]
        date = parse_publication_date(verified.published_at)
        evidence = verified.metadata.get('publication_evidence', ())
        explicit = any(e.get('field') in strong and parse_publication_date(e.get('value')) == date for e in evidence)
        same_second=bool(date is not None and any(second_precision_consensus({date,stamp}) is not None
                            for stamp in candidates(article)))
        if date is not None and same_second and explicit and not verified.metadata.get('publication_conflict'):
            metadata = dict(combined.metadata)
            metadata.pop('publication_conflict', None)
            metadata['publication_conflict_resolved'] = True
            metadata['publication_resolution'] = {'source_document': verified.url, 'value': date.isoformat(), 'method': 'explicit_article_corroboration' if date in candidates(article)
                else 'explicit_article_precision_corroboration'}
            combined = replace(combined, published_at=date, metadata=metadata)
        resolved.append(combined)
    return resolved, errors


async def extract_article_cohort(client, policy, cohort, budget, *, articles=(), checked_at=None, hours=24, max_slots=None, learned_profile=None, source_day_hints=None):
    """Select once across live listings. No historical article cache.

    Round-robin source queues, deduplicated before spending request slots.
    Use the same DOM/lastmod ordering in COLD and FAST for a fixed cohort;
    learned patterns still drive single-source fallback. Redistribute unused
    slots from short/overlapping queues. Attribution includes all advertisers.
    """
    from collections import deque
    from fats_news.discovery.article_candidates import normalize_candidate, publication_day_hints
    baseline = learned_profile or SiteProfile(site_url=policy.root_url)
    if budget.remaining <= 0:
        return {}, []
    slots = min(budget.remaining, max_slots) if max_slots is not None else budget.remaining
    if checked_at is not None:
        from datetime import timedelta
        from fats_news.parsers.dates import parse_publication_date
        from fats_news.parsers.merge import merge_articles
        cutoff = checked_at - timedelta(hours=hours)
        conflicts = [a for a in merge_articles(list(articles)) if a.metadata.get('publication_conflict')
            and a.url not in budget.seen and policy.permits(a.url)
            and any(cutoff <= stamp <= checked_at for raw in a.metadata.get('publication_candidates', ())
                    if (stamp := parse_publication_date(raw)) is not None)]
        slots -= min(len(conflicts), 10, max(0, slots // 4))
    if slots <= 0:
        return {}, []
    # Cached rows occupy the original ranked verification slots. Without
    # this, every cache hit refills the budget with lower-ranked candidates
    # and a warm scan still performs the full cold request count.
    live_dated={normalize_candidate(a.url,policy.root_url) for _,d in cohort for a in d.articles
                if a.published_at is not None and not a.metadata.get("metadata_cache")}
    cached={normalize_candidate(a.url,policy.root_url) for _,d in cohort for a in d.articles
            if a.published_at is not None and a.metadata.get("metadata_cache")} - live_dated
    dated=live_dated
    membership = {}
    queues = []
    for observation, doc in sorted(cohort, key=lambda x: x[0].url):
        pending = {u: None for raw in [a.url for a in doc.articles if a.published_at is None or a.metadata.get("metadata_cache")] + doc.links
                   if (u := normalize_candidate(raw, policy.root_url)) and u not in dated and policy.permits(u)}
        membership[observation.url] = pending
        days = (source_day_hints.get(observation.url, {}) if source_day_hints is not None
                else publication_day_hints(doc.articles, policy.root_url)) if hours == 24 else {}
        ranked = rank_candidates((u for u in pending if u not in budget.seen), baseline,
            lastmods=doc.lastmods, publication_days=days, limit=slots, checked_at=checked_at, hours=hours)
        queues.append(deque(ranked))
    selected = []
    seen = set(budget.seen)
    while queues and len(selected) < slots:
        remaining = []
        for q in queues:
            while q and q[0] in seen:
                q.popleft()
            if q and len(selected) < slots:
                url = q.popleft()
                seen.add(url)
                selected.append(url)
            if q:
                remaining.append(q)
        queues = remaining
    if cached:
        covered={u for u in selected if u in cached}
        # Charge cached slots too, including for later cohorts within this
        # scan, so cache reuse cannot increase the verified candidate budget.
        await budget.reserve([u for u in selected if u in covered],len(covered))
        selected=[u for u in selected if u not in covered]
    if not selected:
        return {}, []
    extracted = await extract_articles(client, policy, baseline, selected,
        max_candidates=len(selected), request_budget=budget, selected_order=True)
    # Only an exact same-URL result is attributed back to its advertiser.
    verified = {source: [a for a in extracted.articles if a.url in urls] for source, urls in membership.items()}
    # Redirected canonical articles remain results, not silently discarded.
    attributed = {a.url for rows in verified.values() for a in rows}
    if cohort:
        verified.setdefault(cohort[0][0].url, []).extend(a for a in extracted.articles if a.url not in attributed)
    return verified, extracted.errors
