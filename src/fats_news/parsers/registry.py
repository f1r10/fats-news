from html import unescape
from datetime import timezone
from urllib.parse import parse_qs

import gzip
import io
import json

from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from lxml import etree

from fats_news.core.models import Article, SourceKind
from fats_news.parsers.dates import parse_publication_date


PARSER_VERSION = 1
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024

SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
NEWS_NS = "http://www.google.com/schemas/sitemap-news/0.9"
ATOM_NS = "http://www.w3.org/2005/Atom"
ATOM03_NS = "http://purl.org/atom/ns#"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RSS1_NS = "http://purl.org/rss/1.0/"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"

JSON_FEED_VERSIONS = {
    "https://jsonfeed.org/version/1",
    "https://jsonfeed.org/version/1.1",
}


class UnsupportedDocument(ValueError):
    pass


@dataclass(slots=True)
class ParsedDocument:
    kind: SourceKind
    parser_id: str
    parser_version: int = PARSER_VERSION

    articles: list[Article] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    # lastmod yalnız discovery siqnalıdır.
    # Publication date kimi istifadə edilmir.
    lastmods: dict[str, datetime] = field(default_factory=dict)

    structure_signature: str = ""


def normalize_url(
    value: str | None,
    base_url: str,
) -> str | None:

    if not isinstance(value, str) or not value.strip():
        return None

    try:
        url = urljoin(base_url, value.strip())
        parsed = urlsplit(url)

        if parsed.scheme not in ("http", "https"):
            return None

        if not parsed.hostname:
            return None

        if parsed.username or parsed.password:
            return None

        # Invalid port validation.
        _ = parsed.port

        return parsed._replace(fragment="").geturl()

    except ValueError:
        return None


def qname(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}" if namespace else name


def clean_text(value) -> str | None:
    if not isinstance(value, str):
        return None

    value = value.strip()
    return value or None


def child_text(element, tag: str) -> str | None:
    if element is None:
        return None

    child = element.find(tag)

    if child is None:
        return None

    return clean_text("".join(child.itertext()))


def decode_document(body: bytes, *, extra_limit=None, account=None) -> bytes:

    if len(body) > MAX_DOCUMENT_BYTES:
        raise UnsupportedDocument("Document too large")

    # .xml.gz sitemap dəstəyi.
    if body.startswith(b"\x1f\x8b"):
        try:
            with gzip.GzipFile(
                fileobj=io.BytesIO(body)
            ) as stream:
                limit = MAX_DOCUMENT_BYTES if extra_limit is None else min(MAX_DOCUMENT_BYTES, extra_limit)
                body = stream.read(limit + 1)
                if account is not None:
                    account(len(body))

        except (OSError, EOFError) as exc:
            raise UnsupportedDocument("Invalid gzip document") from exc

    if len(body) > MAX_DOCUMENT_BYTES:
        raise UnsupportedDocument("Decoded document too large")

    return body


def publisher_publication(value, url):
    # Lazy import avoids the registry -> HTML parser -> registry dependency cycle.
    # Only the existing exact-host publication context may supply a missing timezone.
    from fats_news.parsers.html_publication import resolve_publication
    return resolve_publication(value, url)


def parse_sitemap(
    root,
    base_url: str,
    namespace: str,
) -> ParsedDocument:

    root_name = etree.QName(root).localname

    is_index = root_name == "sitemapindex"

    result = ParsedDocument(
        kind=(
            SourceKind.SITEMAP_INDEX
            if is_index
            else SourceKind.URL_SITEMAP
        ),
        parser_id=(
            "sitemap_index"
            if is_index
            else "url_sitemap"
        ),
    )

    node_name = "sitemap" if is_index else "url"

    seen_links = set()

    for node in root.findall(qname(namespace, node_name)):

        url = normalize_url(
            child_text(node, qname(namespace, "loc")),
            base_url,
        )

        if not url:
            continue

        if url not in seen_links:
            result.links.append(url)
            seen_links.add(url)

        raw_lastmod = child_text(node, qname(namespace, "lastmod"))
        lastmod = parse_publication_date(raw_lastmod)
        # Date-only lastmod is legal sitemap metadata. Approximate midnight
        # UTC for ranking only; never assign it as an article publication.
        if lastmod is None and raw_lastmod and len(raw_lastmod) == 10:
            try:
                lastmod = datetime.strptime(raw_lastmod, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                pass

        if lastmod is not None:
            result.lastmods[url] = lastmod

        if is_index:
            continue

        news = node.find(qname(NEWS_NS, "news"))

        if news is None:
            continue

        result.kind = SourceKind.NEWS_SITEMAP
        result.parser_id = "news_xml"

        publication = news.find(
            qname(NEWS_NS, "publication")
        )

        published = child_text(
            news,
            qname(NEWS_NS, "publication_date"),
        )

        result.articles.append(
            Article(
                url=url,
                title=child_text(
                    news,
                    qname(NEWS_NS, "title"),
                ),
                published_at=publisher_publication(published, url),
                source=child_text(
                    publication,
                    qname(NEWS_NS, "name"),
                ),
                discovery_method="news_sitemap",
                metadata={
                    "language": child_text(
                        publication,
                        qname(NEWS_NS, "language"),
                    ),
                    "publication_field": "news:publication_date",
                    "publication_raw": published[:160] if published else None,
                },
            )
        )

    result.structure_signature = (
        f"xml:{namespace}:{root_name}:{result.parser_id}"
    )

    return result


def parse_rss(root, base_url: str) -> ParsedDocument:

    channel = root.find("channel")

    if channel is None:
        raise UnsupportedDocument("RSS channel is missing")

    result = ParsedDocument(
        kind=SourceKind.RSS,
        parser_id="rss",
        structure_signature="xml:rss:channel:item",
    )

    source = child_text(channel, "title")

    # RSS pagination is only followed when the publisher advertises it.
    for link in channel:
        if etree.QName(link).localname == "link" and link.get("rel") == "next":
            next_url = normalize_url(link.get("href"), base_url)
            if next_url:
                result.links.append(next_url)

    for item in channel.findall("item"):

        url = normalize_url(
            child_text(item, "link"),
            base_url,
        )

        if not url:
            guid = item.find("guid")

            if guid is not None:
                is_permalink = guid.get(
                    "isPermaLink", "true"
                ).lower()

                if is_permalink == "true":
                    candidate = clean_text(guid.text)

                    if candidate and candidate.startswith(
                        ("http://", "https://")
                    ):
                        url = normalize_url(
                            candidate,
                            base_url,
                        )

        if not url:
            continue

        # Some otherwise valid RSS publishers emit a lowercase pubdate.
        # Accept the explicit field only; never substitute lastBuildDate,
        # channel dates, modification dates or unrelated XML namespaces.
        fields=[(child.tag,clean_text("".join(child.itertext()))) for child in item
                if isinstance(child.tag,str) and child.tag.lower()=="pubdate"]
        fields=[(key,value) for key,value in fields if value]
        evidence=[(key,publisher_publication(value,url)) for key,value in fields]
        dates={stamp for _,stamp in evidence if stamp is not None}
        conflict=len(dates)>1 or (len({value for _,value in fields})>1
                                  and any(stamp is None for _,stamp in evidence))
        metadata={"publication_field":fields[0][0] if fields else "pubDate",
                  "publication_raw":fields[0][1][:160] if fields else None}
        if conflict:
            metadata["publication_conflict"]=True
            metadata["publication_candidates"]=sorted(stamp.isoformat() for stamp in dates)
            metadata["publication_evidence"]=[{"field":key,"value":stamp.isoformat()}
                for key,stamp in evidence if stamp is not None]
        result.articles.append(Article(url=url,title=child_text(item,"title"),
            published_at=next(iter(dates)) if len(dates)==1 and not conflict else None,
            source=source,discovery_method="rss",metadata=metadata))

    return result


def parse_rdf_rss(root, base_url: str) -> ParsedDocument:
    channel = root.find(qname(RSS1_NS, "channel"))
    if channel is None:
        raise UnsupportedDocument("RSS 1.0 channel is missing")
    result = ParsedDocument(kind=SourceKind.RSS, parser_id="rss1",
                            structure_signature="xml:rdf:rss1:item")
    source = child_text(channel, qname(RSS1_NS, "title"))
    for item in root.findall(qname(RSS1_NS, "item")):
        url = normalize_url(child_text(item, qname(RSS1_NS, "link")), base_url)
        if not url:
            continue
        issued = child_text(item, qname(DCTERMS_NS, "issued"))
        raw_date = child_text(item, qname(DC_NS, "date"))
        # dc:date is a lifecycle date, not necessarily the publication date.
        # Keep its raw evidence but do not confirm it without an issued value.
        result.articles.append(Article(url=url,
            title=child_text(item, qname(RSS1_NS, "title")),
            published_at=publisher_publication(issued, url), source=source,
            discovery_method="rss1", metadata={"publication_field": "dcterms:issued",
                "feed_date_raw": raw_date}))
    for link in channel.findall(qname(ATOM_NS, "link")):
        if link.get("rel") == "next":
            next_url = normalize_url(link.get("href"), base_url)
            if next_url:
                result.links.append(next_url)
    return result


def parse_atom(root, base_url: str, namespace=ATOM_NS) -> ParsedDocument:
    published_field = "issued" if namespace == ATOM03_NS else "published"
    parser_id = "atom03" if namespace == ATOM03_NS else "atom"

    result = ParsedDocument(
        kind=SourceKind.ATOM,
        parser_id=parser_id,
        structure_signature=f"xml:{namespace}:feed:entry",
    )

    source = child_text(
        root,
        qname(namespace, "title"),
    )

    for link in root.findall(qname(namespace, "link")):
        if link.get("rel") == "next":
            next_url = normalize_url(link.get("href"), base_url)
            if next_url:
                result.links.append(next_url)

    for entry in root.findall(qname(namespace, "entry")):

        url = None

        for link in entry.findall(qname(namespace, "link")):

            if link.get("rel", "alternate") != "alternate":
                continue

            link_type = link.get("type")

            if link_type not in (
                None,
                "text/html",
                "application/xhtml+xml",
            ):
                continue

            url = normalize_url(
                link.get("href"),
                base_url,
            )

            if url:
                break

        if not url:
            continue

        result.articles.append(
            Article(
                url=url,
                title=child_text(
                    entry,
                    qname(namespace, "title"),
                ),
                published_at=publisher_publication(child_text(entry, qname(namespace, published_field)), url),
                source=source,
                discovery_method="atom",
                metadata={
                    "publication_field": published_field,
                    "publication_raw": (child_text(entry, qname(namespace, published_field)) or "")[:160] or None,
                },
            )
        )

    return result


def parse_json_feed(
    body: bytes,
    base_url: str,
) -> ParsedDocument:

    try:
        data = json.loads(body)

    except (ValueError, UnicodeError, RecursionError) as exc:
        raise UnsupportedDocument("Invalid JSON") from exc

    if not isinstance(data, dict):
        raise UnsupportedDocument("Unsupported JSON structure")

    version = data.get("version")

    if not isinstance(version, str):
        raise UnsupportedDocument("JSON Feed version is missing")

    if version not in JSON_FEED_VERSIONS:
        raise UnsupportedDocument("Unsupported JSON Feed version")

    items = data.get("items")

    if not isinstance(items, list):
        raise UnsupportedDocument("JSON Feed items are missing")

    result = ParsedDocument(
        kind=SourceKind.JSON_API,
        parser_id="json_feed",
        structure_signature=f"json_feed:{version}",
    )

    source = clean_text(data.get("title"))

    next_url = normalize_url(
        data.get("next_url"),
        base_url,
    )

    if next_url:
        result.links.append(next_url)

    for item in items:

        if not isinstance(item, dict):
            continue

        url = normalize_url(
            item.get("url"),
            base_url,
        )

        if not url:
            continue

        result.articles.append(
            Article(
                url=url,
                title=clean_text(item.get("title")),
                published_at=publisher_publication(item.get("date_published"), url),
                source=source,
                discovery_method="json_feed",
                metadata={
                    "publication_field": "date_published",
                    "publication_raw": item["date_published"][:160] if isinstance(item.get("date_published"), str) else None,
                },
            )
        )

    return result


def parse_jsonapi_articles(data, base_url):
    """Explicit JSON:API article collection, not arbitrary JSON guessing.

    Resource self links are API identifiers, not public article URLs.
    The supported application profile exposes attributes.url and a
    publication timestamp (datePublished or date_published).
    """
    version = data.get("jsonapi")
    if not isinstance(version, dict) or version.get("version") not in ("1.0", "1.1"):
        raise UnsupportedDocument("Explicit JSON:API version required")
    items = data.get("data")
    if not isinstance(items, list) or "errors" in data:
        raise UnsupportedDocument("Expected JSON:API article collection")
    result = ParsedDocument(kind=SourceKind.JSON_API, parser_id="jsonapi_articles",
                            structure_signature="jsonapi:articles:v1")
    links = data.get("links", {})
    if not isinstance(links, dict):
        raise UnsupportedDocument("Invalid JSON:API pagination links")
    next_link = links.get("next")
    if next_link is not None:
        if isinstance(next_link, dict):
            next_link = next_link.get("href")
        next_url = normalize_url(next_link, base_url)
        if next_url is None:
            raise UnsupportedDocument("Invalid JSON:API next link")
        result.links.append(next_url)
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in ("article", "articles", "news_article", "news_articles", "node--article"):
            raise UnsupportedDocument("Unsupported JSON:API resource type")
        attrs = item.get("attributes")
        if not isinstance(attrs, dict) or not isinstance(item.get("id"), str):
            raise UnsupportedDocument("Invalid JSON:API article resource")
        url = normalize_url(attrs.get("url"), base_url)
        if url is None:
            raise UnsupportedDocument("Missing public article URL")
        fields = [field for field in ("datePublished", "date_published") if field in attrs]
        dates = [publisher_publication(attrs[field], url) for field in fields]
        conflict = len(set(d for d in dates if d is not None)) > 1
        published = dates[0] if dates and not conflict and all(d == dates[0] for d in dates) else None
        result.articles.append(Article(url=url, title=clean_text(attrs.get("title")),
            published_at=published, source=base_url, discovery_method="jsonapi_articles",
            metadata={"publication_field": fields[0] if fields else None,
                      **({"publication_conflict": True,
                          "publication_candidates": sorted({d.isoformat() for d in dates if d is not None})} if conflict else {})}))
    return result


def is_wordpress_posts(url):

    parsed = urlsplit(url)

    route = parse_qs(parsed.query).get(
        "rest_route", [""]
    )[0].rstrip("/")

    return (
        parsed.path.rstrip("/").endswith(
            "/wp-json/wp/v2/posts"
        )
        or route == "/wp/v2/posts"
    )


def parse_wordpress_posts(body, base_url):

    try:
        items = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise UnsupportedDocument("Invalid WordPress JSON") from exc

    if not isinstance(items, list):
        raise UnsupportedDocument("Expected WordPress post list")

    result = ParsedDocument(
        kind=SourceKind.JSON_API,
        parser_id="wordpress_posts",
        structure_signature="json:wordpress:posts:v2",
    )

    for item in items:

        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), int)
            or "date_gmt" not in item
            or "link" not in item
        ):
            raise UnsupportedDocument("Invalid WordPress post schema")

        url = normalize_url(item["link"], base_url)

        if not url:
            continue

        title = item.get("title")

        if isinstance(title, dict):
            title = clean_text(title.get("rendered"))
        else:
            title = clean_text(title)

        result.articles.append(
            Article(
                url=url,
                title=unescape(title) if title else None,
                published_at=parse_publication_date(
                    item["date_gmt"],
                    default_timezone=timezone.utc,
                ),
                source=base_url,
                discovery_method="wordpress_posts",
                metadata={
                    "publication_field": "date_gmt",
                },
            )
        )

    return result


class ParserRegistry:
    """
    Universal structured-document parser.

    No domain-specific parser selection.
    No persistent article storage.
    """

    def parse(
        self,
        body: bytes,
        base_url: str,
        *,
        extra_limit=None,
        account=None,
        allow_custom_json=False,
    ) -> ParsedDocument:

        body = decode_document(body, extra_limit=extra_limit, account=account)

        if not body.strip():
            raise UnsupportedDocument("Empty document")

        # JSON Feed detection.
        if body.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(
            (b"{", b"[")
        ):
            if is_wordpress_posts(base_url):
                return parse_wordpress_posts(body, base_url)

            try:
                data = json.loads(body)
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise UnsupportedDocument("Invalid JSON") from exc
            if isinstance(data, dict) and "jsonapi" in data:
                return parse_jsonapi_articles(data, base_url)
            if not allow_custom_json or (isinstance(data, dict) and 'version' in data):
                return parse_json_feed(body, base_url)
            from fats_news.parsers.custom_json import infer_article_list, parse_known_article_list
            known = parse_known_article_list(data, base_url)
            return known if known is not None else infer_article_list(data, base_url)

        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            recover=False,
            huge_tree=False,
        )

        try:
            # Bütün XML sənədi yalnız bir dəfə parse olunur.
            root = etree.fromstring(body, parser=parser)

        except (etree.XMLSyntaxError, ValueError) as exc:
            raise UnsupportedDocument(
                "Unsupported or invalid XML"
            ) from exc

        if root.getroottree().docinfo.doctype:
            raise UnsupportedDocument("XML DTD is not allowed")

        name = etree.QName(root)
        namespace = name.namespace or ""
        localname = name.localname

        if (
            localname in ("urlset", "sitemapindex")
            and namespace in (
                "",
                SITEMAP_NS,
                SITEMAP_NS.replace("http://", "https://", 1),
            )
        ):
            return parse_sitemap(
                root,
                base_url,
                namespace,
            )

        if localname == "rss" and not namespace:
            return parse_rss(root, base_url)

        if localname == "feed" and namespace in (ATOM_NS, ATOM03_NS):
            return parse_atom(root, base_url, namespace)

        if localname == "RDF" and namespace == RDF_NS:
            return parse_rdf_rss(root, base_url)

        raise UnsupportedDocument(
            f"Unsupported document root: {root.tag}"
        )
