import asyncio
import json

from datetime import datetime, timezone
from urllib.robotparser import RobotFileParser

import httpx
import pytest

from fats_news.brain.models import (
    SiteProfile,
    URLPattern,
)

from fats_news.core.client import HTTPClient

from fats_news.discovery.homepage import AccessPolicy

from fats_news.discovery.articles import ArticleRequestBudget, extract_articles

from fats_news.discovery.article_candidates import (
    extract_html_links,
    rank_candidates,
)

from fats_news.parsers.article import parse_article_html


ROOT = "https://example.com/"
URL = ROOT + "news/1"

DATE = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)


def page(data, extra=""):

    return (
        '<html><head>'
        '<script type="application/ld+json">'
        + json.dumps(data)
        + '</script>'
        + extra
        + '</head><body><h1>Title</h1></body></html>'
    ).encode()


def news_node(**kwargs):

    return {
        "@context": "https://schema.org",
        "@type": "NewsArticle",
        "headline": "News title",
        "datePublished": "2026-12-04T12:00:00Z",
        **kwargs,
    }


def test_jsonld_publication():

    article = parse_article_html(
        page(news_node()),
        URL,
    )

    assert article.published_at == DATE

    assert article.title == "News title"


def test_jsonld_graph():

    article = parse_article_html(
        page({
            "@graph": [
                {"@type": "WebSite"},

                news_node(url=URL),
            ]
        }),
        URL,
    )

    assert article.published_at == DATE


def test_modified_is_not_published():

    article = parse_article_html(
        page({
            "@type": "NewsArticle",
            "dateModified": "2026-12-04T12:00:00Z",
        }),
        URL,
    )

    assert article is not None

    assert article.published_at is None


def test_open_graph_publication():

    article = parse_article_html(
        b"""
        <html><head>
          <meta property="og:type" content="article">
          <meta property="article:published_time"
                content="2026-12-04T16:00:00+04:00">
        </head></html>
        """,
        URL,
    )

    assert article.published_at == DATE


def test_microdata_publication():

    article = parse_article_html(
        b"""
        <html><body>
          <article itemscope
                   itemtype="https://schema.org/NewsArticle">
            <h1>News</h1>
            <time itemprop="datePublished"
                  datetime="2026-12-04T12:00:00Z">
            </time>
          </article>
        </body></html>
        """,
        URL,
    )

    assert article.published_at == DATE


def test_conflicting_dates():

    article = parse_article_html(
        page(
            news_node(),

            '<meta property="article:published_time" '
            'content="2026-12-04T11:00:00Z">',
        ),
        URL,
    )

    assert article.published_at is None

    assert article.metadata["publication_conflict"]


def test_equivalent_timezones_agree():

    article = parse_article_html(
        page(
            news_node(),

            '<meta property="article:published_time" '
            'content="2026-12-04T16:00:00+04:00">',
        ),
        URL,
    )

    assert article.published_at == DATE


def test_related_article_is_not_used():

    article = parse_article_html(
        page(news_node(url=ROOT + "news/other")),
        URL,
    )

    assert article is None


def test_ordinary_listing_is_not_article():

    assert parse_article_html(
        b"<html><body>Latest news</body></html>",
        ROOT,
    ) is None


def test_same_origin_canonical():

    article = parse_article_html(
        page(
            news_node(),

            '<link rel="canonical" href="/news/canonical">',
        ),
        URL,
    )

    assert article.url == ROOT + "news/canonical"


def test_external_canonical_is_not_used():

    article = parse_article_html(
        page(
            news_node(),

            '<link rel="canonical" '
            'href="https://external.example/article">',
        ),
        URL,
    )

    assert article.url == URL


def test_listing_links():

    urls = extract_html_links(
        b"""
        <html><body>
          <a href="/news/1">One</a>
          <a href="/news/1#comments">Duplicate</a>
          <a href="/news/2">Two</a>
          <a href="/photo.jpg">Image</a>
          <a href="https://other.example/news/3">Other</a>
        </body></html>
        """,
        ROOT,
    )

    assert urls == [
        ROOT + "news/1",
        ROOT + "news/2",
    ]


def test_equal_score_links_preserve_dom_order():
    body = b'<a href="/news/b">B</a><a href="/news/a">A</a>'
    assert extract_html_links(body, ROOT) == [ROOT + "news/b", ROOT + "news/a"]


@pytest.mark.asyncio
async def test_concurrent_listing_candidates_use_one_scan_budget():
    requested = []

    async def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=page(news_node()))

    policy = AccessPolicy(root_url=ROOT, allowed=True)
    profile = SiteProfile(site_url=ROOT)
    budget = ArticleRequestBudget(3)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        results = await asyncio.gather(
            extract_articles(client, policy, profile,
                             [ROOT + "news/1", ROOT + "news/2"],
                             max_candidates=2, request_budget=budget),
            extract_articles(client, policy, profile,
                             [ROOT + "news/1", ROOT + "news/3"],
                             max_candidates=2, request_budget=budget),
        )
    assert set(requested) == {ROOT + f"news/{i}" for i in (1, 2, 3)}
    assert len(requested) == 3
    assert sum(len(result.attempted_urls) for result in results) == 3


def test_pattern_ranking():

    profile = SiteProfile(
        site_url=ROOT,

        url_patterns=(
            URLPattern(
                segments=("=news", ":numeric_id"),
                support=100,
            ),
        ),
    )

    urls = rank_candidates(
        [
            ROOT + "contact",
            ROOT + "news/1",
        ],

        profile,

        limit=1,
    )

    assert urls == [URL]


def test_exploration_reserve():

    profile = SiteProfile(
        site_url=ROOT,

        url_patterns=(
            URLPattern(
                segments=("=news", ":numeric_id"),
                support=100,
            ),
        ),
    )

    urls = rank_candidates(
        [
            ROOT + f"news/{i}"
            for i in range(20)
        ] + [
            ROOT + "new-category/article"
        ],

        profile,

        limit=5,
    )

    assert len(urls) == 5

    assert ROOT + "new-category/article" in urls


@pytest.mark.asyncio
async def test_extraction_budget():

    async def handler(request):

        return httpx.Response(
            200,

            content=page(news_node()),
        )

    profile = SiteProfile(site_url=ROOT)

    policy = AccessPolicy(
        root_url=ROOT,
        allowed=True,
    )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await extract_articles(
            client,

            policy,

            profile,

            [
                ROOT + f"news/{i}"
                for i in range(100)
            ],

            max_candidates=5,
        )

        assert client.metrics.http_requests == 5

    assert len(result.articles) == 5


@pytest.mark.asyncio
async def test_robots_policy_is_respected():

    async def handler(request):

        return httpx.Response(
            200,

            content=page(news_node()),
        )

    robots = RobotFileParser()

    robots.parse([
        "User-agent: *",
        "Disallow: /private/",
    ])

    policy = AccessPolicy(
        root_url=ROOT,
        allowed=True,
        robots=robots,
    )

    async with HTTPClient(
        transport=httpx.MockTransport(handler),
    ) as client:

        result = await extract_articles(
            client,

            policy,

            SiteProfile(site_url=ROOT),

            [
                ROOT + "news/1",
                ROOT + "private/news/2",
                "https://other.example/news/3",
            ],
        )

        assert client.metrics.http_requests == 1

    assert len(result.articles) == 1


@pytest.mark.asyncio
async def test_site_learning_reuses_live_feed_dates_without_refetching_article():
    from fats_news.discovery.sources import discover_sources
    from fats_news.core.models import SourceKind
    feed_url=ROOT+"rss.xml"
    novel=ROOT+"news/2"
    calls=[]
    async def handler(request):
        url=str(request.url)
        calls.append(url)
        if url==feed_url:
            return httpx.Response(200,text='<rss><channel><item><title>One</title><link>'+URL+'</link><pubDate>Fri, 04 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>')
        if url==ROOT:
            return httpx.Response(200,text='<html><body><a href="/news/1">One</a><a href="/news/2">Two</a></body></html>')
        assert url==novel, "Known URL should not be requested: "+url
        return httpx.Response(200,content=page(news_node(url=novel)))
    policy=AccessPolicy(root_url=ROOT,allowed=True)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        result=await discover_sources(client,[feed_url,ROOT],policy,
            now=datetime(2026,12,4,13,tzinfo=timezone.utc),
            hours=24,follow_indexes=False,html_listing_urls={ROOT},
            reuse_known_dates=True)
    assert set(calls)=={feed_url,ROOT,novel}
    assert len(calls)==3
    by_url={a.url:a for a in result.source_articles[ROOT]}
    assert by_url[URL].published_at==DATE
    assert by_url[URL].metadata.get("source_document")==feed_url
    assert by_url[novel].published_at==DATE
    assert any(o.kind==SourceKind.RSS for o in result.observations)


def test_learned_listing_excludes_pure_navigation_but_preserves_article_evidence():
    profile = SiteProfile(site_url=ROOT, url_patterns=(
        URLPattern(segments=("=news", ":numeric_id"), support=20, observations=3),
    ))
    body = b"""<html><body><nav>
        <a href="/category">Category</a><a href="/news/1">Known article</a>
        <h2><a href="/new-section/story">Headline</a></h2>
        <a href="/also-in-main">Navigation</a></nav>
        <main><a href="/also-in-main">Story in main</a></main>
        <footer><a href="/privacy">Privacy</a></footer></body></html>"""
    broad = set(extract_html_links(body, ROOT))
    learned = set(extract_html_links(body, ROOT, learned_profile=profile))
    assert broad - learned == {ROOT + "category", ROOT + "privacy"}
    assert learned == {ROOT + "news/1", ROOT + "new-section/story", ROOT + "also-in-main"}
    assert set(extract_html_links(body, ROOT, learned_profile=SiteProfile(site_url=ROOT))) == broad


def test_day_only_publication_hints_prioritize_verification_without_certification():
    from fats_news.core.models import Article
    from fats_news.discovery.article_candidates import publication_day_hints
    old, recent, unknown = (ROOT + "news/" + x for x in ("old", "recent", "unknown"))
    def row(url, raw):
        return Article(url, metadata={"publication_field": "news:publication_date", "publication_raw": raw})
    rows = [row(old, "2026-12-01"), row(recent, "2026-12-04"), row(unknown, "bad")]
    hints = publication_day_hints(rows, ROOT)
    assert rank_candidates([old, unknown, recent], SiteProfile(site_url=ROOT), limit=3,
                           checked_at=DATE, publication_days=hints) == [recent, unknown, old]
    assert all(a.published_at is None for a in rows)
    assert rank_candidates([old, recent], SiteProfile(site_url=ROOT), limit=1,
                           checked_at=DATE, hours=72, publication_days=hints) == [old]
    assert recent not in publication_day_hints(rows + [row(recent, "2026-12-03")], ROOT)


@pytest.mark.asyncio
async def test_day_only_sitemap_budget_checks_recent_day_first():
    from fats_news.core.models import Article, SourceKind
    from fats_news.discovery.articles import extract_article_cohort
    from fats_news.discovery.sources import SourceObservation
    from fats_news.parsers.registry import ParsedDocument
    old, recent = ROOT + "news/old", ROOT + "news/recent"
    def row(url, raw):
        return Article(url, metadata={"publication_field": "news:publication_date", "publication_raw": raw})
    doc = ParsedDocument(kind=SourceKind.NEWS_SITEMAP, parser_id="news_xml",
        articles=[row(old, "2026-12-01"), row(recent, "2026-12-04")])
    requested = []
    def handler(req):
        requested.append(str(req.url))
        return httpx.Response(200, content=page(news_node()))
    policy = AccessPolicy(root_url=ROOT, allowed=True)
    obs = SourceObservation(url=ROOT + "news.xml")
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        rows, _ = await extract_article_cohort(client, policy, [(obs, doc)],
            ArticleRequestBudget(1), checked_at=DATE, hours=24)
    assert requested == [recent]
    assert rows[obs.url][0].published_at == DATE


def test_tasnim_banner_redirect_filter_does_not_change_other_publishers():
    from fats_news.discovery.article_candidates import is_candidate, rank_candidates
    from fats_news.brain.models import SiteProfile
    for host in ("tasnimnews.ir","www.tasnimnews.ir"):
        root="https://"+host+"/"
        assert not is_candidate(root+"ads/redirect/2339",root)
        news=root+"fa/news/2026/12/07/123/story"
        assert rank_candidates([root+"ads/redirect/2339",news],SiteProfile(root))==[news]
    root="https://publisher.example.com/"
    assert is_candidate(root+"ads/redirect/2339",root)
