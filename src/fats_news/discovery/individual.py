"""Opt-in publisher-specific recovery without broad sitemap expansion.

Patterns are observed article paths, never URL-generation templates.
Local-clock hypotheses are reported separately from confirmed publication times.
"""
from collections import Counter, deque
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
import asyncio
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fats_news.core.client import HTTPClient, ScanResourceLimit
from fats_news.core.models import Article, ScanMetrics, SourceKind
from fats_news.core.publication_context import isolated_publication_scan, bind_publication
from fats_news.discovery.homepage import discover_robots, USER_AGENT
from fats_news.discovery.article_candidates import normalize_candidate
from fats_news.discovery.alternative_sources import scan_approved_feeds
from fats_news.discovery.structured_lists import JsonListSource
from fats_news.parsers.article import parse_article_html, clean_text
from fats_news.parsers.html_dom import html_document
from fats_news.parsers.html_publication import local_timestamp, parse_listing_html
from fats_news.parsers.dates import parse_publication_date, classify_articles
from fats_news.parsers.registry import ParserRegistry
from fats_news.parsers.merge import merge_articles


@dataclass(frozen=True)
class Route:
    root: str
    sources: tuple[str, ...]
    path: str
    zones: tuple[str, ...] = ()
    # Source facts from live V4 evidence and reviewed public pages.
    method: str = "listing"


ROUTES = {
    "masrawy.com": Route("https://www.masrawy.com/", ("Today", "channel/news"),
        r"/(?:news|sports|arts|islameyat|howa_w_hya|autos)/[^/]+/details/\d{4}/\d{1,2}/\d{1,2}/\d+/[^/]+", ("Africa/Cairo",)),
    "alanbatnews.net": Route("https://alanbatnews.net/", ("sitemap.xml", "", "eng/"),
        r"/(?:eng/)?article/\d+", ("Asia/Amman",), "sitemap_then_listing"),
    "alwakaai.com": Route("https://alwakaai.com/", ("",),
        r"/article/\d+", ("Asia/Amman",)),
    "almamlakatv.com": Route("https://almamlakatv.com/", ("ar/news", "ar"),
        r"/ar/(?:business/)?news/[^/]+", ("Asia/Amman",)),
    "al-sharq.com": Route("https://al-sharq.com/", ("category/latestNews/1", ""),
        r"/(?:article|opinion)/\d{1,2}/\d{1,2}/\d{4}/[^/]+", ("Asia/Qatar",)),
    "gunaz.tv": Route("https://gunaz.tv/", ("az/latest-news", "fa/latest-news", "en/latest-news"),
        r"/(?:az|fa|en)/post/\d+", ("Asia/Baku", "Asia/Tehran")),
    "maspero.eg": Route("https://www.maspero.eg/", ("", "egynews", "economy", "sport"),
        r"/[^/]+/\d{4}/\d{1,2}/\d{1,2}/\d+/[^/]+", ("Africa/Cairo",)),
    "gazeta.ru": Route("https://www.gazeta.ru/", ("news/",),
        r"/[^/]+/(?:news/)?\d{4}/\d{1,2}/\d{1,2}/[^/]+\.shtml", ("Europe/Moscow",)),
}
SKY = "news.sky.com"
XINHUA = "english.news.cn"
SPECIAL = (SKY, XINHUA)
SKY_FEEDS = tuple("https://feeds.skynews.com/feeds/rss/" + name + ".xml"
                  for name in ("home", "world", "uk", "politics", "us", "business", "technology"))
XINHUA_URL = "https://english.news.cn/list/ds_a950c54446a0421f9b94c0b053efdf33.json"
WEEKDAYS = r"(?:السبت|الأحد|الاحد|الاثنين|الإثنين|الثلاثاء|الأربعاء|الاربعاء|الخميس|الجمعة)"


def article_link(value, base, route):
    url = normalize_candidate(value, base)
    if not url:
        return None
    p, origin = urlsplit(url), urlsplit(route.root)
    if (p.scheme != origin.scheme or p.netloc != origin.netloc
            or p.username or p.password or not re.fullmatch(route.path, p.path)):
        return None
    # Keep query variants separate: never synthesize an unadvertised URL.
    return url


def path_day(url):
    path = urlsplit(url).path
    for pattern, reverse in ((r"/(\d{4})/(\d{1,2})/(\d{1,2})/", False),
                             (r"/(\d{1,2})/(\d{1,2})/(\d{4})/", True)):
        m = re.search(pattern, path)
        if m:
            a, b, c = map(int, m.groups())
            try:
                return datetime(c,b,a).date() if reverse else datetime(a,b,c).date()
            except ValueError:
                return None
    return None


def local_clock(raw):
    if not isinstance(raw, str) or len(raw) > 160:
        return None
    text = " ".join(raw.split())
    text = re.sub(r"^(?:تاريخ النشر|تاريخ الإنشاء)\s*:\s*", "", text)
    # Alwakaai: "الأحد - 6-12-2026 - 7:04 PM".
    m = re.fullmatch(WEEKDAYS + r"\s*-\s*(\d{1,2}-\d{1,2}-\d{4})\s*-\s*(\d{1,2}:\d{2}\s*(?:am|pm))", text, re.I)
    if m:
        text = m[2] + " " + m[1]
    return local_timestamp(text)


def header_clocks(body, url, host, title):
    """Bounded article-header evidence, not a document-wide date search."""
    try:
        doc = html_document(body)
    except (ValueError, TypeError):
        return []
    headings = doc.xpath("//h1 | //h2 | //h3")
    h = [n for n in headings if clean_text(n.text_content()) == title
         and not n.xpath("ancestor::nav | ancestor::aside | ancestor::footer")]
    if not h:
        h = [n for n in headings if n.tag == "h1"
             and not n.xpath("ancestor::nav | ancestor::aside | ancestor::footer")]
    if len(h) != 1:
        return []
    values = set()
    for node in h[0].xpath('following::*[position() <= 60]'):
        if not isinstance(node.tag, str):
            continue
        if node.tag in ("h1","h2","h3","h4") or (node.tag == "p" and len(node.text_content()) > 180):
            break
        if any(isinstance(x.tag,str) and (x.tag in ("nav","aside","footer","script","style")
                or re.search(r"\b(?:updated|modified|update)\b", x.get("class","").replace("_","-"), re.I)
                or "dateModified" in x.get("itemprop","").split())
               for x in (node,*node.iterancestors())):
            continue
        raw = clean_text(node.get("datetime") or node.get("content") or node.text_content())
        if not raw or len(raw) > 160:
            continue
        if host in ("alanbatnews.net","alwakaai.com"):
            if not re.match(r"^تاريخ النشر\s*:", raw):
                continue
        elif host == "almamlakatv.com":
            if not re.match(r"^تاريخ الإنشاء\s*:", raw):
                continue
        elif host == "masrawy.com":
            if not re.fullmatch(r"\d{1,2}:\d{2}\s*[صم]\s+\d{1,2}/\d{1,2}/\d{4}", raw):
                continue
        elif host == "gunaz.tv":
            if not re.fullmatch(r"\d{4}\.\d{1,2}\.\d{1,2},\s*\d{1,2}:\d{2}", raw):
                continue
        else:
            # Other routes rely on explicit structured publication fields.
            continue
        clock = local_clock(raw)
        if clock is not None and (path_day(url) is None or path_day(url) == clock.date()):
            values.add(clock)
    return sorted(values)


def clocks_from_article(article):
    raw = article.metadata.get("publication_raw", [])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [c for value in raw[:16] if (c := local_clock(value)) is not None]


def article_evidence(body, url, host, route):
    # The generic parser still handles strong publication metadata first.
    article = parse_article_html(body, url)
    if article is None or not article_link(article.url, url, route):
        return None, []
    if article.metadata.get("publication_conflict"):
        return article, []
    clocks = set(clocks_from_article(article))
    clocks.update(header_clocks(body, article.url, host, article.title))
    # A date embedded in the path is corroboration/ranking, not publication.
    day = path_day(article.url)
    if day is not None and any(c.date() != day for c in clocks):
        return article, []
    # Some metadata includes seconds while the display rounds to minutes.
    if len({c.replace(second=0,microsecond=0) for c in clocks}) > 1:
        return article, []
    return article, sorted(clocks)


def rank_queues(queues, route, now, hours, limit):
    earliest = (now - timedelta(hours=hours, days=1)).date()
    latest = (now + timedelta(days=1)).date()
    def key(url):
        day = path_day(url)
        leaf = urlsplit(url).path.rstrip("/").rsplit("/",1)[-1]
        # Prioritize advertised recent path dates or descending observed IDs.
        # IDs are never enumerated and neither signal confirms publication.
        return (0 if day and earliest <= day <= latest else 2 if day else 1,
                -int(leaf) if leaf.isdigit() and len(leaf) <= 12 else 0)
    pending = [deque(sorted(dict.fromkeys(q), key=key)) for q in queues]
    selected = []
    seen = set()
    while pending and len(selected) < limit:
        remaining = []
        for q in pending:
            while q and q[0] in seen:
                q.popleft()
            if q and len(selected) < limit:
                u = q.popleft()
                selected.append(u)
                seen.add(u)
            if q:
                remaining.append(q)
        pending = remaining
    return selected


def evaluate(articles, clocks, zones, now, hours):
    """Same-URL aware timestamps can corroborate an otherwise naive clock.

    A hypothesis needs >=3 distinct aware article matches and no contrary
    observations. Calibration is diagnostic only; it does not change Brain
    or promote any naive publication date in this experimental scanner.
    """
    cutoff = now - timedelta(hours=hours)
    rows = {a.url: a for a in classify_articles(merge_articles(articles), hours=hours, now=now)}
    result = {}
    for zone in zones:
        matches, contradictions, hypotheses = set(), set(), []
        for url, values in clocks.items():
            a = rows.get(url)
            if a is None or a.metadata.get("publication_conflict"):
                continue
            stamps = {parse_publication_date(c,default_timezone=ZoneInfo(zone)) for c in values}
            stamps.discard(None)
            if not stamps or len({v.replace(second=0,microsecond=0) for v in stamps}) != 1:
                continue
            value = max(stamps)
            if a.published_at:
                if abs((a.published_at-value).total_seconds()) < 60:
                    matches.add(url)
                else:
                    contradictions.add(url)
            elif cutoff <= value <= now:
                hypotheses.append({"url":url,"candidate_published_at":value.isoformat(),
                                   "date_status":"TIMEZONE_HYPOTHESIS"})
        result[zone] = {"same_article_matches":len(matches),
                        "contradictions":len(contradictions),
                        "corroborated":len(matches)>=3 and not contradictions,
                        "hypothetical_recent_count":len(hypotheses),
                        "hypothetical_recent":hypotheses}
    return list(rows.values()), result


@isolated_publication_scan
async def scan_individual(host, hours=24, *, now=None, transport=None, limit=24,
                          sleep=asyncio.sleep):
    if host not in ROUTES or not 1 <= hours <= 720 or not 1 <= limit <= 40:
        raise ValueError("Invalid individual recovery request")
    route = ROUTES[host]
    # Explicitly ignore existing operator/Brain timezone assumptions here.
    bind_publication(route.root, None, None)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    started = time.monotonic()
    metrics = ScanMetrics()
    articles, queues, clocks, errors, traces = [], [], {}, [], []
    stopped = False
    last_request = None
    async with HTTPClient(metrics=metrics, transport=transport,retries=0,
                          max_requests=limit+len(route.sources)+4,
                          max_total_bytes=24*1024*1024,max_elapsed_seconds=90,
                          max_source_documents=len(route.sources)) as client:
        policy = await discover_robots(client,route.root,exact_origin=True)
        delay = policy.robots.crawl_delay(USER_AGENT) if policy.robots else None
        delay = max(0.0, float(delay or 0))
        last_request = time.monotonic()
        if not policy.allowed:
            stopped = True
            errors.extend(policy.errors or ["Robots policy unavailable"])
        async def fetch(url):
            nonlocal stopped,last_request
            if (stopped or not policy.permits(url) or client.resource_limited
                    or client.access_blocked(url) or client.rate_limited(url) or client.server_blocked(url)):
                return None
            wait = max(0,delay-(time.monotonic()-last_request))
            if wait:
                if time.monotonic()-started+wait >= 85:
                    stopped = True
                    errors.append("Crawl delay exceeds remaining recovery time")
                    return None
                await sleep(wait)
            try:
                resp = await client.get(url,url_guard=policy.source_guard(url),secure_source_redirect=True)
                traces.append({"url":url,"status":resp.status_code})
                if resp.status_code in (401,403,429) or client.access_blocked(url):
                    stopped = True
                return resp if resp.status_code == 200 and not client.access_blocked(url) else None
            except (ScanResourceLimit,ValueError,OSError) as exc:
                stopped = True
                errors.append(f"{type(exc).__name__}: {exc}")
                return None
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                if client.access_blocked(url) or client.rate_limited(url) or client.server_blocked(url):
                    stopped = True
                return None
            finally:
                last_request = time.monotonic()
        for suffix in route.sources:
            url = route.root+suffix
            resp = await fetch(url)
            if resp is None:
                continue
            metrics.executed_sources += 1
            candidates = []
            if suffix.endswith(".xml"):
                try:
                    doc = ParserRegistry().parse(resp.content,resp.url,
                        extra_limit=client.decoded_document_budget(),account=client.account_decoded_document)
                    if doc.kind in (SourceKind.NEWS_SITEMAP,SourceKind.URL_SITEMAP):
                        candidates = [a.url for a in doc.articles]+doc.links
                        articles.extend(a for a in doc.articles if article_link(a.url,resp.url,route))
                except Exception as exc:
                    errors.append(f"{url}: {type(exc).__name__}")
            else:
                try:
                    dom = html_document(resp.content)
                    # Preserve the publisher's DOM ordering, not generic navigation scores.
                    candidates = [n.get("href") for n in dom.xpath("//a[@href]")
                                  if not n.xpath("ancestor::nav | ancestor::footer | ancestor::aside")]
                    cards = [a for a in parse_listing_html(resp.content,resp.url)
                             if article_link(a.url,resp.url,route)]
                    articles.extend(cards)
                    for a in cards:
                        clocks.setdefault(a.url,[]).extend(clocks_from_article(a))
                except (ValueError,TypeError) as exc:
                    errors.append(f"{url}: {type(exc).__name__}")
            metrics.parsed_documents += 1
            queues.append([v for raw in candidates if (v := article_link(raw,resp.url,route)) and policy.permits(v)])
        selected = rank_queues(queues,route,now,hours,limit)
        # Aware listing/feed evidence needs no article request. Local clocks
        # still benefit from same-URL corroboration, so keep those candidates.
        dated = {a.url for a in merge_articles(articles) if a.published_at is not None and a.url not in clocks}
        for url in selected:
            if url in dated:
                continue
            resp = await fetch(url)
            if resp is None:
                if stopped:
                    break
                continue
            if not article_link(resp.url,url,route):
                continue
            a, values = article_evidence(resp.content,resp.url,host,route)
            metrics.parsed_documents += 1
            if a is not None:
                articles.append(a)
                if values:
                    clocks.setdefault(a.url,[]).extend(values)
    rows,hypotheses = evaluate(articles,clocks,route.zones,now,hours)
    counts = dict(Counter(a.date_status.value for a in rows))
    metrics.duration_ms = (time.monotonic()-started)*1000
    return {"publisher":host,"method":route.method,"checked_at":now.isoformat(),
            "coverage":"unverified","counts":counts,"metrics":asdict(metrics),
            "candidate_urls":len(set(u for q in queues for u in q)),
            "selected_urls":len(selected),"stopped":stopped,"source_trace":traces,
            "errors":errors,"timezone_hypotheses":hypotheses,
            "confirmed":[{"url":a.url,"published_at":a.published_at.isoformat()} for a in rows if a.date_status.value=="CONFIRMED"]}


async def scan_special(host, hours=24, *, now=None, transport=None):
    if host == SKY:
        report = await scan_approved_feeds("https://news.sky.com/",hours,SKY_FEEDS,now=now,transport=transport,
                   max_requests=14,max_total_bytes=8*1024*1024,max_elapsed_seconds=40,max_source_documents=7)
        return {"publisher":host,"method":"official_section_rss","coverage":"unverified",
                "status":report.status,"counts":report.counts,"metrics":asdict(report.metrics),
                "executed_sources":report.executed_sources,"errors":report.errors,
                "confirmed":[{"url":a.url,"published_at":a.published_at.isoformat()} for a in report.confirmed]}
    if host != XINHUA:
        raise ValueError("Unknown special publisher")
    # Archive-supplied UTC+8 is a test hypothesis, not globally activated.
    desc = JsonListSource(XINHUA_URL,("datasource",),("publishUrl",),("publishTime",),("title",),
                          publication_timezone="Asia/Shanghai")
    report = await scan_approved_feeds("https://english.news.cn/",hours,[],json_lists=[desc],
                now=now,transport=transport,max_requests=4,max_total_bytes=8*1024*1024,
                max_elapsed_seconds=30,max_source_documents=1)
    return {"publisher":host,"method":"single_exact_json","coverage":"unverified",
            "status":report.status,"counts":{"CONFIRMED":0},"metrics":asdict(report.metrics),
            "executed_sources":report.executed_sources,"errors":report.errors,
            "timezone_hypothesis":"Asia/Shanghai (supplied archive override UTC+8)",
            "hypothetical_recent_count":len(report.confirmed),
            "hypothetical_recent":[{"url":a.url,"candidate_published_at":a.published_at.isoformat(),
                                    "date_status":"TIMEZONE_HYPOTHESIS"} for a in report.confirmed],
            "confirmed":[]}
