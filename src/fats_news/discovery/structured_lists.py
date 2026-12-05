"""Operator-declared JSON collection snapshots; no schema inference or URL fetching."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import json
import os
import re
import unicodedata

from fats_news.core.models import Article
from fats_news.discovery.canonical import canonical_root
from fats_news.parsers.dates import parse_publication_date

MAX_ROWS = 2000
MAX_PROFILES_BYTES = 256 * 1024
PATH_PART = re.compile(r"[A-Za-z0-9_@-]{1,100}\Z")


def _path(value, *, root=False):
    if not isinstance(value, list) or len(value) > 12 or (not root and not value):
        raise ValueError('JSON field paths must be arrays of 1–12 object keys (items_path may be empty)')
    if any(not isinstance(p, str) or not PATH_PART.fullmatch(p) for p in value):
        raise ValueError('Invalid JSON field path')
    return tuple(value)


@dataclass(frozen=True, slots=True)
class JsonListSource:
    url: str
    items_path: tuple[str, ...]
    url_path: tuple[str, ...]
    published_path: tuple[str, ...]
    title_path: tuple[str, ...] | None = None
    timestamp_unit: str = 'text'
    publication_timezone: str | None = None


def load_json_lists(target):
    """Only exact-origin local mappings, not publisher-controlled instructions."""
    from fats_news.discovery.alternative_sources import approved_feeds
    path = Path(os.getenv('FAST_NEWS_PUBLISHER_JSON_FILE', 'data/publisher-json-sources.json'))
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > MAX_PROFILES_BYTES:
        raise ValueError('Invalid JSON source configuration file (max 256 KiB)')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('JSON source configuration must be an object')
    key = canonical_root(target)
    if key not in data:
        return []
    rows = data[key]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError('Configure 1–32 JSON list sources per exact origin')
    found = {}
    for row in rows:
        allowed = {'url','items_path','url_path','published_path','title_path','timestamp_unit','publication_timezone'}
        if not isinstance(row, dict) or set(row) - allowed or not {'url','items_path','url_path','published_path'} <= set(row):
            raise ValueError('Invalid JSON list descriptor')
        url = approved_feeds(target, [row['url']])[0]
        pub = _path(row['published_path'])
        # Reject obvious non-publication fields. Operator must verify semantics
        # of custom fields against publisher documentation independently.
        if any(s in ''.join(pub).lower().replace('_','').replace('-','')
               for s in ('lastmod','modified','updated','indexed','seendate','observed','created')):
            raise ValueError('published_path must identify a publication timestamp, not another event')
        unit = row.get('timestamp_unit','text')
        if unit not in ('text','seconds','milliseconds'):
            raise ValueError('timestamp_unit must be text, seconds or milliseconds')
        zone = row.get('publication_timezone')
        if zone is not None:
            if unit != 'text' or not isinstance(zone, str) or not zone or len(zone) > 100:
                raise ValueError('publication_timezone requires a named IANA zone and text timestamps')
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
                raise ValueError('Invalid publication_timezone') from exc
        src = JsonListSource(url, _path(row['items_path'],root=True), _path(row['url_path']), pub,
                             _path(row['title_path']) if 'title_path' in row else None, unit, zone)
        if url in found and found[url] != src:
            raise ValueError('Conflicting descriptors for one endpoint')
        found[url] = src
    return list(found.values())


def _value(node, path):
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _date(value, unit, publication_timezone=None):
    if unit == 'text':
        return parse_publication_date(value, default_timezone=ZoneInfo(publication_timezone) if publication_timezone else None) if isinstance(value, str) else None
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value / (1000 if unit == 'milliseconds' else 1), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def parse_json_list(body, source, response_url, publisher):
    """Parse bounded, explicitly mapped data. Dates are never inferred."""
    from fats_news.discovery.alternative_sources import publisher_link
    payload = json.loads(body)
    rows = _value(payload, source.items_path)
    if not isinstance(rows, list):
        raise ValueError('Configured items_path did not resolve to a JSON array')
    articles = []
    for row in rows[:MAX_ROWS]:
        raw = _value(row, source.url_path)
        if (not isinstance(raw, str) or not raw or len(raw) > 8192
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw)
            or '\\' in raw):
            continue
        try:
            link = publisher_link(urljoin(response_url, raw), publisher)
        except ValueError:
            continue
        if not link:
            continue
        published = _date(_value(row, source.published_path), source.timestamp_unit, source.publication_timezone)
        title = _value(row, source.title_path) if source.title_path else None
        if isinstance(title, str):
            title = ' '.join(''.join(c for c in title if unicodedata.category(c) not in ('Cc','Cf')).split())[:1000] or None
        else:
            title = None
        articles.append(Article(link, title=title, published_at=published, source=response_url,
                                discovery_method='configured_json_list', metadata={
                                    'source_document': response_url,
                                    'publication_field': '.'.join(source.published_path)}))
    return articles, len(rows) > MAX_ROWS
