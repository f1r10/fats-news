import gzip
import json

from datetime import datetime, timezone

import pytest

from fats_news.core.models import SourceKind
from fats_news.parsers import registry as module
from fats_news.parsers.registry import (
    ParserRegistry,
    UnsupportedDocument,
)


BASE = "https://example.com/sitemap.xml"

DATE = datetime(
    2026, 12, 4, 12, 0,
    tzinfo=timezone.utc,
)

NEWS_XML = b'''
<urlset
 xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
 xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
 <url>
   <loc>https://example.com/news/1</loc>
   <news:news>
     <news:publication>
       <news:name>Example News</news:name>
       <news:language>az</news:language>
     </news:publication>
     <news:publication_date>
       2026-12-04T16:00:00+04:00
     </news:publication_date>
     <news:title>Test article</news:title>
   </news:news>
 </url>
</urlset>
'''


def test_news_sitemap():

    result = ParserRegistry().parse(NEWS_XML, BASE)

    assert result.kind == SourceKind.NEWS_SITEMAP
    assert result.parser_id == "news_xml"
    assert result.parser_version == 1

    article = result.articles[0]

    assert article.url == "https://example.com/news/1"
    assert article.title == "Test article"
    assert article.source == "Example News"
    assert article.published_at == DATE
    assert article.metadata["language"] == "az"


def test_xml_is_parsed_only_once(monkeypatch):

    original = module.etree.fromstring
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(
        module.etree,
        "fromstring",
        counted,
    )

    ParserRegistry().parse(NEWS_XML, BASE)

    assert calls == 1


def test_gzip_sitemap():

    result = ParserRegistry().parse(
        gzip.compress(NEWS_XML),
        BASE,
    )

    assert result.parser_id == "news_xml"
    assert len(result.articles) == 1


def test_sitemap_index():

    body = b'''
    <sitemapindex
      xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap>
        <loc>/news-sitemap.xml</loc>
      </sitemap>
      <sitemap>
        <loc>/archive.xml</loc>
      </sitemap>
    </sitemapindex>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.kind == SourceKind.SITEMAP_INDEX
    assert result.links == [
        "https://example.com/news-sitemap.xml",
        "https://example.com/archive.xml",
    ]
    assert not result.articles


def test_lastmod_is_not_publication_date():

    body = b'''
    <urlset
      xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url>
        <loc>https://example.com/article</loc>
        <lastmod>2026-12-04T12:00:00Z</lastmod>
      </url>
    </urlset>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.kind == SourceKind.URL_SITEMAP
    assert not result.articles

    assert result.lastmods[
        "https://example.com/article"
    ] == DATE


def test_rss():

    body = b'''
    <rss version="2.0">
      <channel>
        <title>Example News</title>
        <item>
          <title>RSS article</title>
          <link>https://example.com/rss/1</link>
          <pubDate>Fri, 04 Dec 2026 12:00:00 GMT</pubDate>
        </item>
      </channel>
    </rss>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.kind == SourceKind.RSS
    assert result.parser_id == "rss"
    assert len(result.articles) == 1
    assert result.articles[0].published_at == DATE


def test_rss_lastbuilddate_is_not_used():

    body = b'''
    <rss version="2.0">
      <channel>
        <lastBuildDate>
          Fri, 04 Dec 2026 12:00:00 GMT
        </lastBuildDate>
        <item>
          <link>https://example.com/1</link>
        </item>
      </channel>
    </rss>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.articles[0].published_at is None


def test_atom_published():

    body = b'''
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom News</title>
      <entry>
        <title>Article</title>
        <link href="https://example.com/atom/1"/>
        <published>2026-12-04T12:00:00Z</published>
        <updated>2026-12-04T14:00:00Z</updated>
      </entry>
    </feed>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.kind == SourceKind.ATOM
    assert result.articles[0].published_at == DATE


def test_atom_updated_is_not_publication_date():

    body = b'''
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <link href="https://example.com/atom/1"/>
        <updated>2026-12-04T12:00:00Z</updated>
      </entry>
    </feed>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.articles[0].published_at is None


def test_json_feed():

    body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "title": "JSON News",
        "next_url": "/feed/page/2",
        "items": [
            {
                "url": "https://example.com/json/1",
                "title": "JSON Article",
                "date_published": "2026-12-04T12:00:00Z",
            },
        ],
    }).encode()

    result = ParserRegistry().parse(body, BASE)

    assert result.parser_id == "json_feed"
    assert result.articles[0].published_at == DATE
    assert result.links == [
        "https://example.com/feed/page/2"
    ]


def test_json_modified_date_is_not_used():

    body = json.dumps({
        "version": "https://jsonfeed.org/version/1",
        "items": [
            {
                "url": "https://example.com/1",
                "date_modified": "2026-12-04T12:00:00Z",
            },
        ],
    }).encode()

    result = ParserRegistry().parse(body, BASE)

    assert result.articles[0].published_at is None


def test_invalid_xml():

    with pytest.raises(UnsupportedDocument):
        ParserRegistry().parse(b"<broken>", BASE)


def test_xml_dtd_rejected():

    body = b'''
    <!DOCTYPE rss [
      <!ENTITY xxe SYSTEM "file:///etc/passwd">
    ]>
    <rss>
      <channel>
        <title>&xxe;</title>
      </channel>
    </rss>
    '''

    with pytest.raises(UnsupportedDocument):
        ParserRegistry().parse(body, BASE)


def test_unsupported_json():

    with pytest.raises(UnsupportedDocument):
        ParserRegistry().parse(
            b'{"unknown": true}',
            BASE,
        )


def test_invalid_link_is_skipped():

    body = b'''
    <urlset>
      <url>
        <loc>javascript:alert(1)</loc>
      </url>
      <url>
        <loc>https://example.com/news#section</loc>
      </url>
    </urlset>
    '''

    result = ParserRegistry().parse(body, BASE)

    assert result.links == [
        "https://example.com/news"
    ]


def test_structure_signature_is_domain_independent():

    registry = ParserRegistry()

    first = registry.parse(
        NEWS_XML,
        "https://example.com",
    )

    second = registry.parse(
        NEWS_XML.replace(
            b"example.com",
            b"another-site.org",
        ),
        "https://another-site.org",
    )

    assert first.structure_signature == second.structure_signature
    assert first.parser_id == second.parser_id


@pytest.mark.parametrize("tag",["pubDate","pubdate"])
def test_reviewed_masrawy_rss_date_format_with_explicit_zone(tag,monkeypatch):
    # The date format and path shape were observed in the publisher feed.
    # This minimal fixture is not a byte-for-byte network response.
    url="https://www.masrawy.com/news/news_egypt/details/2026/12/6/3090069/story"
    xml=f"<rss><channel><item><link>{url}</link><title>Story</title><{tag}>12/6/2026 9:42:47 PM</{tag}></item></channel></rss>".encode()
    monkeypatch.delenv("FAST_NEWS_SITE_TIMEZONES",raising=False)
    a=ParserRegistry().parse(xml,"https://www.masrawy.com/rss/feed/35/egypt").articles[0]
    assert a.published_at is None
    assert a.metadata["publication_raw"]=="12/6/2026 9:42:47 PM"
    monkeypatch.setenv("FAST_NEWS_SITE_TIMEZONES",'{"www.masrawy.com":"Africa/Cairo"}')
    a=ParserRegistry().parse(xml,"https://www.masrawy.com/rss/feed/35/egypt").articles[0]
    assert a.published_at==datetime(2026,12,6,19,42,47,tzinfo=timezone.utc)
    assert ParserRegistry().parse(xml.replace(b"12/6/2026",b"6/12/2026"),"https://www.masrawy.com/rss/feed/35/egypt").articles[0].published_at is None


def test_rss_lowercase_explicit_field_conflict_is_not_silently_overridden():
    xml=b"<rss><channel><item><link>https://example.com/news/1</link><pubDate>Sun, 06 Dec 2026 12:00:00 GMT</pubDate><pubdate>Sun, 06 Dec 2026 13:00:00 GMT</pubdate></item></channel></rss>"
    a=ParserRegistry().parse(xml,BASE).articles[0]
    assert a.published_at is None
    assert a.metadata["publication_conflict"]
