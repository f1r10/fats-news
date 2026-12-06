import json

from fats_news.parsers.html_dom import html_document

from fats_news.core.models import Article
from fats_news.brain.store import site_key

from fats_news.parsers.dates import (
    parse_publication_date,
    second_precision_consensus,
)

from fats_news.parsers.registry import (
    normalize_url,
)


from fats_news.parsers.html_publication import (
    resolve_publication,
    visible_article_dates,
    local_timestamp,
)


ARTICLE_TYPES = {
    "Article",
    "NewsArticle",
    "ReportageNewsArticle",
    "AnalysisNewsArticle",
    "OpinionNewsArticle",
    "BackgroundNewsArticle",
    "ReviewNewsArticle",
    "BlogPosting",
    "LiveBlogPosting",
}


def clean_text(value):

    if not isinstance(value, str):
        return None

    return " ".join(value.split()) or None


def schema_types(value):

    if isinstance(value, str):
        value = [value]

    if not isinstance(value, list):
        return set()

    return {
        item.rstrip("/").rsplit("/", 1)[-1]

        for item in value

        if isinstance(item, str)
    }


def jsonld_nodes(value):

    if isinstance(value, list):

        for item in value:
            yield from jsonld_nodes(item)

    elif isinstance(value, dict):

        yield value

        graph = value.get("@graph")

        if isinstance(graph, (list, dict)):
            yield from jsonld_nodes(graph)

        entity = value.get("mainEntity")

        if isinstance(entity, (list, dict)):
            yield from jsonld_nodes(entity)


def same_origin_url(value, base_url):

    url = normalize_url(value, base_url)

    if not url:
        return None

    try:

        if site_key(url) == site_key(base_url):
            return url

    except ValueError:
        pass

    return None


def meta_values(document):

    result = {}

    for element in document.xpath("//head//meta"):

        key = (
            element.get("property")
            or element.get("name")
            or ""
        ).strip().lower()

        value = clean_text(
            element.get("content")
        )

        if key and value:

            result.setdefault(
                key, []
            ).append(value)

    return result


def parse_article_html(
    body: bytes,
    url: str,
) -> Article | None:
    """
    Extract explicit article publication evidence.

    Modification dates and URL dates are never used.
    """

    if not body.strip():
        return None

    try:

        document = html_document(body)

    except (ValueError, TypeError):
        return None

    metadata = meta_values(document)

    canonical = url

    for element in document.xpath("//head/link[@href]"):

        rel = element.get("rel", "").lower().split()

        if "canonical" not in rel:
            continue

        candidate = same_origin_url(
            element.get("href"),
            url,
        )

        if candidate and candidate != site_key(url):

            canonical = candidate
            break

    identities = {url, canonical}

    matching_nodes = []
    unbound_nodes = []

    # --------------------------------------------------------
    # JSON-LD
    # --------------------------------------------------------

    for element in document.xpath("//script[@type]"):

        media_type = (
            element.get("type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )

        if media_type != "application/ld+json":
            continue

        raw = element.text or ""

        if len(raw) > 2 * 1024 * 1024:
            continue

        try:

            data = json.loads(raw)

            nodes = list(jsonld_nodes(data))

        except (ValueError, RecursionError):
            continue

        for node in nodes:

            if not (
                schema_types(node.get("@type"))
                & ARTICLE_TYPES
            ):
                continue

            identifiers = []

            for field in (
                "url",
                "mainEntityOfPage",
            ):

                value = node.get(field)

                if isinstance(value, dict):

                    value = (
                        value.get("@id")
                        or value.get("url")
                    )

                if isinstance(value, str) and value.strip():

                    identifiers.append(value)

            normalized = {
                normalize_url(value, url)

                for value in identifiers
            }

            if normalized & identities:

                matching_nodes.append(node)

            elif not identifiers:

                unbound_nodes.append(node)

    nodes = matching_nodes

    if not nodes and len(unbound_nodes) == 1:

        nodes = unbound_nodes

    dates = []
    raw_dates = []
    title = None

    def publication(value):

        if (
            local_timestamp(value) is not None
            or local_timestamp(
                value, calendar="jalali"
            ) is not None
        ):
            raw_dates.append(value)

        return resolve_publication(value, url)

    article_evidence = bool(nodes)

    for node in nodes:

        title = title or clean_text(
            node.get("headline")
        )

        published = publication(
            node.get("datePublished")
        )

        if published is not None:

            dates.append(
                (
                    "jsonld:datePublished",
                    published,
                )
            )

    # --------------------------------------------------------
    # OPEN GRAPH
    # --------------------------------------------------------

    if any(
        value.lower() == "article"

        for value in metadata.get("og:type", [])
    ):

        article_evidence = True

    for value in metadata.get(
        "article:published_time", []
    ):

        article_evidence = True

        published = publication(value)

        if published is not None:

            dates.append(
                (
                    "og:article:published_time",
                    published,
                )
            )

    # --------------------------------------------------------
    # HTML MICRODATA
    # --------------------------------------------------------

    scopes = []

    for element in document.xpath("//*[@itemtype]"):

        item_types = element.get(
            "itemtype", ""
        ).split()

        if schema_types(item_types) & ARTICLE_TYPES:

            scopes.append(element)

    # Do not guess which article is primary on
    # pages containing many distinct article scopes.
    if len(scopes) == 1:

        article_evidence = True

        for element in scopes[0].xpath(
            './/*[@itemprop]'
        ):

            properties = element.get(
                "itemprop", ""
            ).split()

            if "datePublished" not in properties:
                continue

            raw = (
                element.get("content")
                or element.get("datetime")
                or clean_text(element.text_content())
            )

            published = publication(raw)

            if published is not None:

                dates.append(
                    (
                        "microdata:datePublished",
                        published,
                    )
                )

    if not article_evidence:
        return None

    if not dates:

        for raw in visible_article_dates(document, url):

            published = publication(raw)

            if published is not None:
                dates.append(("visible_publication", published))

    # --------------------------------------------------------
    # TITLE
    # --------------------------------------------------------

    if not title:

        title = next(
            iter(metadata.get("og:title", [])),
            None,
        )

    if not title:

        headings = document.xpath("//h1")

        if headings:

            title = clean_text(
                headings[0].text_content()
            )

    if not title:

        titles = document.xpath("//title")

        if titles:

            title = clean_text(
                titles[0].text_content()
            )

    # --------------------------------------------------------
    # PUBLICATION CONSENSUS
    # --------------------------------------------------------

    unique_dates = {
        value for _, value in dates
    }

    article_metadata = {
        "parser_id": "html_article",

        "publication_raw": list(dict.fromkeys(raw_dates)),

        "publication_evidence": [
            {
                "field": field,
                "value": value.isoformat(),
            }

            for field, value in dates
        ],
    }

    published_at = next(iter(unique_dates)) if len(unique_dates)==1 else None
    if len(unique_dates)>1:
        strong={"jsonld:datePublished","og:article:published_time","microdata:datePublished"}
        fields={field for field,_ in dates}
        # Require two distinct explicit publication fields on the same
        # article page, not just arbitrary timestamps from unrelated cards.
        if len(fields)>=2 and fields<=strong:
            published_at=second_precision_consensus(unique_dates)
        if published_at is None:
            article_metadata["publication_conflict"]=True
        else:
            article_metadata["publication_precision_consensus"]="same_second_coarse_and_fine"
            article_metadata["publication_precision_candidates"]=sorted(d.isoformat() for d in unique_dates)

    return Article(
        url=canonical,

        title=title,

        published_at=published_at,

        source=site_key(url),

        discovery_method="html_article",

        metadata=article_metadata,
    )
