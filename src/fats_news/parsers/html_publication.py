import json
import os
import re

from datetime import datetime
from email.utils import parsedate_to_datetime
from persiantools.jdatetime import JalaliDate
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fats_news.parsers.html_dom import html_document

from fats_news.core.models import Article
from fats_news.parsers.dates import parse_publication_date, parse_display_timestamp
from fats_news.discovery.article_candidates import normalize_candidate


from fats_news.core.publication_context import (
    publication_settings,
)


MONTHS = dict(zip(
    "января февраля марта апреля мая июня июля августа "
    "сентября октября ноября декабря".split(),
    range(1, 13),
))


ARABIC_MONTHS = dict(zip(
    "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر".split(),
    range(1,13),
))
ARABIC_MONTHS.update({"ابريل":4,"اغسطس":8,"اكتوبر":10})


def local_timestamp(value, *, calendar=None):

    if not isinstance(value, str):
        return None

    value = " ".join(value.split())

    # Normalize non-standard JSON-LD publication timestamps.
    # Example: 2026-12-04 : 23:35:00

    malformed_iso = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2})"
        r"\s+:\s+"
        r"([0-9]{2}:[0-9]{2}:[0-9]{2})",
        value,
    )

    if malformed_iso:
        value = "T".join(malformed_iso.groups())


    persian_digits = any(
        char in "۰۱۲۳۴۵۶۷۸۹"
        for char in value
    )

    value = value.translate(str.maketrans(
        "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
        "01234567890123456789",
    ))

    jalali = re.fullmatch(
        r"(1[2345]\d{2})[./-](\d{1,2})[./-](\d{1,2})"
        r"[, ]+\s*(\d{1,2}):(\d{2})",
        value,
    )

    if jalali and (persian_digits or calendar == "jalali"):

        if calendar != "jalali":
            return None

        try:

            year, month, day, hour, minute = map(
                int, jalali.groups()
            )

            converted = JalaliDate(
                year, month, day
            ).to_gregorian()

            return datetime(
                converted.year,
                converted.month,
                converted.day,
                hour,
                minute,
            )

        except (ValueError, OverflowError):
            return None


    try:
        result = datetime.fromisoformat(value)
        if ":" in value and result.tzinfo is None:
            return result
    except ValueError:
        pass

    display = parse_display_timestamp(value)
    if display is not None and display.tzinfo is None:
        return display

    # Observed public Masrawy article display: 02:47 م الأحد 06 ديسمبر 2026.
    # The local clock is parsed independently of timezone authorization.
    named_arabic = re.fullmatch(
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([صم])\s+"
        r"(?:(?:السبت|الأحد|الاحد|الاثنين|الإثنين|الثلاثاء|الأربعاء|الاربعاء|الخميس|الجمعة)\s+)?"
        r"(\d{1,2})\s+([^\s]+)\s+(20\d{2})",value)
    if named_arabic:
        hour,minute,second,marker,day,month,year=named_arabic.groups()
        if month in ARABIC_MONTHS and 1<=int(hour)<=12:
            try:
                return datetime(int(year),ARABIC_MONTHS[month],int(day),
                    int(hour)%12+(12 if marker=="م" else 0),int(minute),int(second or 0))
            except ValueError:
                return None
    # An RFC-style feed may omit the offset. Parse the clock only;
    # resolve_publication still requires explicit publisher configuration.
    if re.fullmatch(r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+)?\d{1,2}\s+"
                    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
                    r"(?:19|20)\d{2}\s+\d{2}:\d{2}(?::\d{2})?",value,re.I):
        try:
            parsed=parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return parsed
        except (ValueError,TypeError,OverflowError):
            pass

    numeric = re.fullmatch(
        r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})"
        r"[, ]+\s*(\d{1,2}):(\d{2})",
        value,
    )

    russian = re.fullmatch(
        r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})"
        r"\s+(\d{1,2}):(\d{2})",
        value.lower(),
    )

    try:

        if numeric:
            return datetime(*map(int, numeric.groups()))

        if russian:
            day, month, year, hour, minute = russian.groups()

            if month in MONTHS:
                return datetime(
                    int(year), MONTHS[month], int(day),
                    int(hour), int(minute),
                )

    except ValueError:
        pass

    return None


def reviewed_masrawy_clock(value, url):
    """Observed Masrawy RSS clock: M/D/YYYY h:mm:ss AM/PM.

    Do not generalize ambiguous numeric date order to other publishers.
    The advertised article path must corroborate the calendar day;
    it never supplies a publication timestamp by itself.
    """
    if not isinstance(value,str) or len(value)>160:
        return None
    parsed=urlsplit(url)
    if parsed.hostname not in {"masrawy.com","www.masrawy.com"} or parsed.username or parsed.password:
        return None
    raw=re.fullmatch(r"(\d{1,2})/(\d{1,2})/(20\d{2})\s+(\d{1,2}):(\d{2}):(\d{2})\s+(AM|PM)",
        " ".join(value.split()),re.I)
    path=re.search(r"/details/(20\d{2})/(\d{1,2})/(\d{1,2})/\d+/",parsed.path)
    if not raw or not path:
        return None
    month,day,year,hour,minute,second=map(int,raw.groups()[:6])
    if (year,month,day)!=tuple(map(int,path.groups())) or not 1<=hour<=12:
        return None
    try:
        return datetime(year,month,day,hour%12+(12 if raw[7].upper()=="PM" else 0),minute,second)
    except ValueError:
        return None


def resolve_publication(value, url):

    explicit = parse_publication_date(value)

    if explicit is not None:
        return explicit

    zone_name, calendar = publication_settings(url)

    local = local_timestamp(
        value,
        calendar=calendar,
    )

    if local is None and calendar in (None,"gregorian"):
        local=reviewed_masrawy_clock(value,url)

    if local is None or not zone_name:
        return None

    zone = ZoneInfo(zone_name)

    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)

    if first.utcoffset() != second.utcoffset():
        return None

    return parse_publication_date(first)


def date_values(container, *, article_url=None):

    values = []

    for node in container.iter():

        if not isinstance(node.tag, str):
            continue

        classes = set(re.split(
            r"[\s_-]+",
            node.get("class", "").lower(),
        ))

        properties = node.get("itemprop", "").split()

        # Modification labels on enclosing elements must not leak into publication evidence.
        if any(
            set(re.split(r"[\s_-]+", part.get("class", "").lower()))
            & {"modified", "updated", "update"}
            or "dateModified" in part.get("itemprop", "").split()
            for part in (node, *node.iterancestors())
        ):
            continue

        if "dateModified" in properties:
            continue

        raw = (
            node.get("datetime")
            or node.get("content")
            or " ".join(node.text_content().split())
        )
        # Recognize explicit publication labels only in bounded date text.
        # Almamlaka distinguishes its article creation and update timestamps;
        # that creation label is not generalized to other publishers.
        host = (urlsplit(article_url).hostname or "").removeprefix("www.") if article_url else ""
        label = re.match(r"^(?:تاريخ النشر|publish date|publication date)\s*:\s*", raw, re.I) if len(raw) <= 160 else None
        if label is None and host == "almamlakatv.com" and len(raw) <= 160:
            label = re.match(r"^تاريخ الإنشاء\s*:?\s*", raw)
        if label:
            raw = raw[label.end():].strip()
        elif not (
            "datePublished" in properties
            or node.tag == "time"
            or classes & {"date", "published", "pubdate", "tarix"}
        ):
            continue

        if (
            local_timestamp(raw) is not None
            or local_timestamp(
                raw, calendar="jalali"
            ) is not None
            or parse_publication_date(raw) is not None
        ):
            values.append(raw)

    return list(dict.fromkeys(values))


def visible_article_dates(document, url=None):

    values = []

    for heading in document.xpath(
        "//h1 | //h2 | //h3 | //h4"
    ):

        parent = heading.getparent()

        if parent is None:
            continue

        if heading.xpath(
            "ancestor::nav | ancestor::aside | ancestor::footer"
        ):
            continue

        classes = heading.get("class", "").lower()

        if heading.tag != "h1" and not re.search(
            r"article[-_ ]?title|headline|post[-_ ]?title",
            classes,
        ):
            continue

        if len(parent.xpath(
            ".//h1 | .//h2 | .//h3 | .//h4"
        )) != 1:
            continue

        values.extend(date_values(parent, article_url=url))

    return list(dict.fromkeys(values))


def listing_jsonld(document, base_url):
    """Accept explicit article entries in an advertised ItemList, not dates
    on arbitrary objects or the listing itself."""
    from fats_news.parsers.article import ARTICLE_TYPES, schema_types, jsonld_nodes
    from fats_news.parsers.merge import merge_articles
    from fats_news.brain.store import site_key
    found = []
    for script in document.xpath('//script[@type]'):
        if script.get('type', '').split(';', 1)[0].strip().lower() != 'application/ld+json':
            continue
        raw = script.text or ''
        if len(raw) > 2 * 1024 * 1024:
            continue
        try:
            nodes = list(jsonld_nodes(json.loads(raw)))
        except (ValueError, RecursionError):
            continue
        for node in nodes:
            if 'ItemList' not in schema_types(node.get('@type')):
                continue
            entries = node.get('itemListElement')
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                item = entry.get('item') if 'ListItem' in schema_types(entry.get('@type')) else entry
                if not isinstance(item, dict) or not schema_types(item.get('@type')) & ARTICLE_TYPES:
                    continue
                url = normalize_candidate(item.get('url'), base_url) if isinstance(item.get('url'), str) else None
                if not url or url == base_url or site_key(url) != site_key(base_url):
                    continue
                title = item.get('headline') or item.get('name')
                if not isinstance(title, str) or not title.strip():
                    continue
                raw_date = item.get('datePublished')
                if not isinstance(raw_date, str):
                    continue
                found.append(Article(url=url, title=title.strip(), source=base_url,
                    published_at=resolve_publication(raw_date, url), discovery_method='html_listing',
                    metadata={'publication_raw': raw_date, 'publication_field': 'ItemList.datePublished'}))
    return merge_articles(found)


def parse_listing_html(body, base_url):

    document = html_document(body)

    found = listing_jsonld(document, base_url)

    for card in document.xpath(
        "//article | //li | //div[@class] | //a[@href][.//time or .//*[@itemprop='datePublished']]"
    ):

        if card.xpath(
            "ancestor::nav | ancestor::aside | ancestor::footer"
        ):
            continue

        if card.tag == "div":

            classes = card.get("class", "").lower()

            if not re.search(
                r"article[-_ ]?item|news[-_ ]?item|"
                r"post[-_ ]?item|[-_ ]card\b|news[-_ ]?(?:box|block)\b",
                classes,
            ):
                continue

        dates = date_values(card)

        if len(dates) != 1:
            continue

        links = {}

        # When a card wraps the headline link itself, include that link too.
        # A unique headline URL is stronger than category/tag navigation links.
        anchors = card.xpath("self::a[@href] | .//a[@href]")
        headline_anchors = [a for a in anchors if a.xpath(
            "ancestor::h2 | ancestor::h3 | ancestor::h4 | .//h2 | .//h3 | .//h4"
        )]
        if headline_anchors:
            anchors = headline_anchors
        for node in anchors:

            url = normalize_candidate(
                node.get("href"), base_url
            )

            if not url or url == base_url:
                continue

            if (
                urlsplit(url).netloc
                != urlsplit(base_url).netloc
                or urlsplit(url).scheme
                != urlsplit(base_url).scheme
            ):
                continue

            title = " ".join(node.text_content().split())

            if not title:
                title = " ".join(node.xpath(".//img/@alt"))

            if len(title) >= 12:
                links[url] = title

        # Avoid associating one date with multiple articles.
        if len(links) != 1:
            continue

        url, title = next(iter(links.items()))

        raw = dates[0]

        found.append(Article(
            url=url,
            title=title,
            published_at=resolve_publication(raw, url),
            source=base_url,
            discovery_method="html_listing",
            metadata={
                "publication_raw": raw,
                "publication_field": "listing_card",
            },
        ))

    # Require a repeated card structure across distinct article URLs.
    from fats_news.parsers.merge import merge_articles
    return merge_articles(found) if len({article.url for article in found}) >= 2 else []
