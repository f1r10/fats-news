"""Local publisher source hints. Catalog data never grants access permissions."""
from pathlib import Path
from urllib.parse import urlsplit
import json
import os
import re

from fats_news.core.client import HTTPClient
from fats_news.discovery.canonical import canonical_root

MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_SITES = 10000
MAX_HINTS = 16
MAX_LISTING_HINTS = 4
HOST_RE = re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')


def public_url(value, *, endpoint=False):
    """Syntactic validation only; the engine independently validates DNS/IP."""
    if (not isinstance(value, str) or not value or len(value) > 4096
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or '\\' in value):
        raise ValueError('Invalid catalog URL')
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.fragment
            or parsed.port not in (None, 443 if parsed.scheme == 'https' else 80)):
        raise ValueError('Invalid catalog URL origin')
    host = parsed.hostname.rstrip('.').encode('idna').decode('ascii').lower()
    if (not HOST_RE.fullmatch(host) or host.endswith(('.local', '.localhost', '.internal', '.test', '.invalid'))
            or host.rsplit('.', 1)[-1].isdigit()):
        raise ValueError('Catalog requires public DNS hostnames')
    if endpoint and (parsed.path in ('', '/') and not parsed.query):
        raise ValueError('Catalog source must be a non-root endpoint')
    return str(HTTPClient.validate_url(value))


def catalog_key(url):
    """Count www/apex as one publisher; keep exact origins for access policy."""
    return urlsplit(public_url(url)).hostname.removeprefix('www.')


def load_catalog(path=None):
    path = Path(path or os.getenv('FAST_NEWS_PUBLISHER_CATALOG', 'data/publisher-catalog.json'))
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > MAX_CATALOG_BYTES:
        raise ValueError('Publisher catalog must be a JSON file of at most 4 MiB')
    payload = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(payload, dict) or payload.get('schema_version') != 1
            or not isinstance(payload.get('sites'), dict) or len(payload['sites']) > MAX_SITES):
        raise ValueError('Invalid publisher catalog schema')
    return payload['sites']


def catalog_sources(policy, *, path=None, listing=False):
    """Return only currently permitted exact-origin source hints.

    Cross-origin hints remain diagnostics, never become authorization. A
    catalog does not establish a canonical redirect, publication date, or
    completeness. All sources use the ordinary HTTP budgets and parsers.
    """
    if not policy.allowed:
        return []
    sites = load_catalog(path)
    entry = sites.get(canonical_root(policy.root_url), {})
    if not isinstance(entry, dict):
        raise ValueError('Invalid catalog publisher entry')
    field = 'listing_sources' if listing else 'sources'
    limit = MAX_LISTING_HINTS if listing else MAX_HINTS
    values = entry.get(field, [])
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError(f'Invalid catalog {field} list (maximum {limit})')
    found = []
    for value in values:
        try:
            url = public_url(value, endpoint=not listing)
        except (ValueError, UnicodeError):
            continue
        if not policy.in_scope(url):
            policy.record_external_hint(url)
            continue
        if policy.permits(url) and url not in found:
            found.append(url)
    return found
