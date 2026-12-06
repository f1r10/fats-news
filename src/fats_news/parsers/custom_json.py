"""Conservative inference of publisher-advertised article list schemas.

Only explicit publication fields, a consistent URL/title mapping and multiple
same-origin article records qualify. No endpoints are guessed or fetched here.
"""
from datetime import datetime, timezone
from hashlib import sha256
from itertools import islice
import json
import unicodedata
from urllib.parse import urljoin, urlsplit

from fats_news.core.models import Article, SourceKind
from fats_news.parsers.registry import publisher_publication

MAX_ROWS = 2000
MAX_NODES = 128
MAX_DEPTH = 5
URL_KEYS = {'url', 'link', 'articleurl', 'publishurl', 'canonicalurl', 'weburl', 'permalink'}
DATE_KEYS = {'datepublished', 'publishedat', 'firstpublished', 'publishtime', 'publicationdate', 'publishedtime'}
TITLE_KEYS = {'title', 'headline'}


def _key(value):
    return value.lower().replace('_', '').replace('-', '')


def _walk(value):
    stack = [((), value)]
    visited = 0
    while stack and visited < MAX_NODES:
        path, node = stack.pop()
        visited += 1
        yield path, node
        if isinstance(node, dict) and len(path) < MAX_DEPTH:
            for k, v in islice(node.items(), MAX_NODES):
                if isinstance(k, str) and len(k) <= 100 and isinstance(v, (dict, list)):
                    if len(stack) < MAX_NODES:
                        stack.append((path + (k,), v))


def _fields(row):
    stack = [((), row)]
    visited = 0
    found = [[], [], []]
    while stack and visited < MAX_NODES:
        path, obj = stack.pop()
        visited += 1
        if not isinstance(obj, dict):
            continue
        for key, value in islice(obj.items(), MAX_NODES):
            if not isinstance(key, str) or len(key) > 100:
                continue
            p = path + (key,)
            if isinstance(value, dict) and len(p) < MAX_DEPTH and len(stack) < MAX_NODES:
                stack.append((p, value))
            elif not isinstance(value, (dict, list)):
                for keys, bucket in zip((URL_KEYS, DATE_KEYS, TITLE_KEYS), found):
                    if _key(key) in keys:
                        bucket.append(p)
    return found


def _at(row, path):
    for key in path:
        if not isinstance(row, dict):
            return None
        row = row.get(key)
    return row


def _timestamp(value, url):
    if isinstance(value, str):
        return publisher_publication(value, url), 'text'
    if type(value) not in (int, float):
        return None, None
    # Distinguish Unix seconds from milliseconds by non-overlapping date
    # ranges, rather than accepting arbitrary IDs as epoch timestamps.
    candidates = []
    for scale, unit in ((1, 'seconds'), (1000, 'milliseconds')):
        try:
            dt = datetime.fromtimestamp(value / scale, tz=timezone.utc)
            if 1990 <= dt.year <= 2100:
                candidates.append((dt, unit))
        except (ValueError, OverflowError, OSError):
            pass
    return candidates[0] if len(candidates) == 1 else (None, None)


def _link(value, base_url):
    if (not isinstance(value, str) or not value or len(value) > 4096
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or '\\' in value):
        return None
    try:
        base = urlsplit(base_url)
        link = urlsplit(urljoin(base_url, value))
        # Do not infer cross-origin articles or API/self/navigation links.
        if (link.scheme != base.scheme or link.hostname != base.hostname
                or (link.port or (443 if link.scheme == 'https' else 80)) != (base.port or (443 if base.scheme == 'https' else 80))
                or link.username is not None or link.password is not None
                or link.path in ('', '/', base.path)
                or link.path.lower().endswith(('.json', '.xml', '.rss', '.atom', '.css', '.js'))):
            return None
        return link._replace(fragment='').geturl()
    except ValueError:
        return None


def infer_article_list(data, base_url):
    from fats_news.parsers.registry import ParsedDocument, UnsupportedDocument, clean_text
    if isinstance(data, dict) and ('errors' in data or 'error' in data or 'version' in data or 'jsonapi' in data):
        raise UnsupportedDocument('Unknown or invalid versioned JSON schema')
    matches = []
    for items_path, rows in _walk(data):
        if not isinstance(rows, list) or not 3 <= len(rows) <= MAX_ROWS:
            continue
        if any(not isinstance(row, dict) for row in rows):
            continue
        # All rows must agree on one mapping. Multiple date, URL or title
        # fields are ambiguous and require an operator-configured descriptor.
        sample = rows[:min(12, len(rows))]
        fields = [_fields(row) for row in sample]
        common = [set(fields[0][i]).intersection(*(set(f[i]) for f in fields[1:])) for i in range(3)]
        if any(len(x) != 1 for x in common):
            continue
        url_path, date_path, title_path = [next(iter(paths)) for paths in common]
        articles = []
        units = set()
        urls = set()
        for row in rows:
            # Additional explicit publication fields can contradict the chosen
            # mapping. Reject the collection instead of silently choosing one.
            if set(_fields(row)[1]) != {date_path}:
                break
            url = _link(_at(row, url_path), base_url)
            title = clean_text(_at(row, title_path))
            if title:
                title = ' '.join(''.join(c for c in title if unicodedata.category(c) not in ('Cc', 'Cf')).split())
            dt, unit = _timestamp(_at(row, date_path), url or base_url)
            if not url or not title or dt is None:
                break
            units.add(unit)
            urls.add(url)
            articles.append(Article(url=url, title=title[:1000], published_at=dt,
                source=base_url, discovery_method='inferred_json_list',
                metadata={'publication_field': '.'.join(date_path)}))
        if len(articles) != len(rows) or len(units) != 1 or len(urls) < 3:
            continue
        schema = [items_path, url_path, date_path, title_path, next(iter(units))]
        signature = 'inferred_json_list:v1:' + sha256(json.dumps(schema).encode()).hexdigest()
        matches.append(ParsedDocument(kind=SourceKind.JSON_API, parser_id='inferred_json_list',
                                      articles=articles, structure_signature=signature))
        if len(matches) > 1:
            raise UnsupportedDocument('Multiple possible article collections; explicit mapping required')
    if len(matches) != 1:
        raise UnsupportedDocument('No unambiguous custom article collection')
    return matches[0]


# Exact endpoint and field names from the supplied publisher profile.
# Unlike schema inference, a known mapping may preserve undated articles.
XINHUA_LIST = 'https://english.news.cn/list/ds_a950c54446a0421f9b94c0b053efdf33.json'


def parse_known_article_list(data, base_url):
    from fats_news.parsers.registry import ParsedDocument, UnsupportedDocument, clean_text
    if base_url != XINHUA_LIST:
        return None
    rows = data.get('datasource') if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise UnsupportedDocument('Invalid Xinhua collection schema')
    articles = []
    for row in rows:
        if not isinstance(row, dict):
            raise UnsupportedDocument('Invalid Xinhua collection row')
        url = _link(row.get('publishUrl'), base_url)
        title = clean_text(row.get('title'))
        raw = row.get('publishTime')
        if not url or not title or not isinstance(raw, str) or not raw.strip() or len(raw) > 160:
            continue
        dt, _ = _timestamp(raw, url)
        articles.append(Article(url=url, title=title[:1000], published_at=dt,
            source=base_url, discovery_method='known_xinhua_list',
            metadata={'publication_field': 'publishTime', 'publication_raw': raw}))
    if rows and not articles:
        raise UnsupportedDocument('No valid Xinhua article entries')
    return ParsedDocument(kind=SourceKind.JSON_API, parser_id='known_xinhua_list',
                          articles=articles, structure_signature='known_xinhua_list:v1')
