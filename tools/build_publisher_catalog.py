#!/usr/bin/env python3
"""Build a local, unverified publisher catalog from operator-supplied datasets.

This never scans publishers, executes archive code, or copies article content.
Third-party source URLs are candidates, not access grants or coverage proof.
"""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import os
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen
from zipfile import ZipFile

from fats_news.discovery.canonical import canonical_root, canonical_redirect_allowed
from fats_news.discovery.publisher_catalog import (
    MAX_CATALOG_BYTES, MAX_HINTS, MAX_LISTING_HINTS, MAX_SITES, public_url, catalog_key,
)

# Pinned public source snapshots, verified via GitHub blob identifiers.
INPUTS = {
    'rss-directory.json': (
        'https://raw.githubusercontent.com/yavuz/news-feed-list-of-countries/'
        'baaa5b833799ba2473ff6ae08804fde710037aaf/active-feeds-auto-generated.json',
        '7c13503217ec4b4d60cd9cb0ff37b72820d5fce9',
    ),
    'news-domains.csv': (
        'https://raw.githubusercontent.com/yang3kc/list_of_news_domains/'
        '7c88993aa83687ca36885529d10c62ac30a00021/data/output/news_domains.csv',
        'a9d078f8967511880d9f4f91daf1928255e70a29',
    ),
}
# Reviewed public publisher listings, not authorization or coverage proof.
# Source: publisher pages examined on 2026-12-06. Only apply when importing
# the corresponding authoritative profile. Preserve exact origins.
REVIEWED_LISTINGS = {
    'https://www.masrawy.com/': (
        'https://www.masrawy.com/Today',
        'https://www.masrawy.com/channel/news',
    ),
    'https://al-sharq.com/': (
        'https://al-sharq.com/category/latestNews/1',
    ),
    'https://alanbatnews.net/': (
        'https://alanbatnews.net/',
    ),
}
MAX_INPUT_BYTES = 16 * 1024 * 1024
NON_PUBLISHER_HOSTS = {'news.google.com', 'news.yahoo.com', 'uk.news.yahoo.com', 'youtube.com', 'medium.com', 'feedburner.com'}
PRIORITY = (
    'https://www.abc.net.au/', 'https://www.vedomosti.ru/', 'https://www.cbc.ca/',
    'https://www.reuters.com/', 'https://elpais.com/', 'https://www.news.cn/',
    'https://english.news.cn/', 'https://oxu.az/', 'https://apa.az/',
    'https://report.az/', 'https://az.trend.az/', 'https://qafqazinfo.az/',
    'https://azertag.az/', 'https://media.az/', 'https://teleqraf.az/',
    'https://www.ansa.it/', 'https://www.bbc.com/', 'https://www.npr.org/',
)


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode()
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError('Output exceeds 4 MiB catalog limit')
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def git_blob(raw):
    return hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()


def fetch_inputs(folder):
    """Download only the two pinned public datasets, never the listed sites."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, (url, sha) in INPUTS.items():
        path = folder / name
        if path.is_file() and path.stat().st_size <= MAX_INPUT_BYTES and git_blob(path.read_bytes()) == sha:
            paths.append(path)
            continue
        # No unbounded downloads. A pinned Git blob hash also checks that the
        # fetched artifact matches the inspected repository snapshot.
        with urlopen(url, timeout=30) as response:
            raw = response.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES or git_blob(raw) != sha:
            raise ValueError(f'Input size/hash mismatch: {name}')
        fd, tmp = tempfile.mkstemp(prefix='.' + name + '.', dir=folder)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        paths.append(path)
    return paths


def read_input(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError(f'Input missing or too large: {path}')
    return path.read_text(encoding='utf-8-sig')


class CatalogBuilder:
    def __init__(self):
        self.entries = {}
        self.queue = {}
        self.skipped = 0
        self.input_notes = []

    def add(self, url, endpoints=(), provenance='operator', *, listings=()):
        try:
            origin = canonical_root(public_url(url))
            key = catalog_key(origin)
            if key in NON_PUBLISHER_HOSTS or key.startswith(('feeds.', 'rss.', 'syndication.')) or key.endswith('.amazonaws.com'):
                raise ValueError('Aggregator or feed-host candidate')
        except (ValueError, UnicodeError):
            self.skipped += 1
            return
        if key not in self.queue:
            self.queue[key] = origin
        elif urlsplit(self.queue[key]).scheme == 'http' and urlsplit(origin).scheme == 'https':
            self.queue[key] = origin
        entry = self.entries.setdefault(origin, {'sources': [], 'provenance': []})
        if provenance not in entry['provenance']:
            entry['provenance'].append(provenance)
        candidates = [(value, 'sources', MAX_HINTS) for value in endpoints]
        candidates.extend((value, 'listing_sources', MAX_LISTING_HINTS) for value in listings)
        for value, field, limit in candidates:
            try:
                endpoint = public_url(value, endpoint=field == 'sources')
                endpoint_root = canonical_root(endpoint)
                # Restrict automatic hints to same origin or the narrow
                # www/apex, HTTP-to-HTTPS canonical family. Each endpoint
                # remains under its own exact origin, checked at scan time.
                if not canonical_redirect_allowed(origin, endpoint_root):
                    self.skipped += 1
                    continue
                selected = self.entries.setdefault(endpoint_root, {'sources': [], 'provenance': []})
                if provenance not in selected['provenance']:
                    selected['provenance'].append(provenance)
                values = selected.setdefault(field, [])
                if endpoint not in values and len(values) < limit:
                    values.append(endpoint)
            except (ValueError, UnicodeError):
                self.skipped += 1

    def rss_directory(self, path):
        data = json.loads(read_input(path))
        if not isinstance(data, dict):
            raise ValueError('Expected country-to-publications directory')
        # Round-robin countries rather than taking only large countries.
        groups = [rows for _, rows in sorted(data.items()) if isinstance(rows, list)]
        for i in range(max((len(g) for g in groups), default=0)):
            for group in groups:
                if i >= len(group) or not isinstance(group[i], dict):
                    continue
                row = group[i]
                feeds = row.get('publication_rss_feed_uris', [])
                endpoints = [f.get('uri') for f in feeds if isinstance(f, dict)] if isinstance(feeds, list) else []
                self.add(row.get('publication_website_uri'), endpoints, 'rss-directory')
        self.input_notes.append({'source': 'rss-directory', 'repository': 'https://github.com/yavuz/news-feed-list-of-countries',
                                 'input_sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()})

    def domains_csv(self, path):
        reader = csv.DictReader(io.StringIO(read_input(path)))
        if 'domain' not in (reader.fieldnames or []):
            raise ValueError('Expected a domain CSV column')
        for row in reader:
            host = (row.get('domain') or '').strip()
            if not host or any(c in host for c in '/?#@:'):
                self.skipped += 1
                continue
            self.add('https://' + host + '/', provenance='domain-corpus')
            if len(self.queue) >= MAX_SITES:
                break
        self.input_notes.append({'source': 'domain-corpus', 'repository': 'https://github.com/yang3kc/list_of_news_domains',
                                 'citation': 'https://doi.org/10.5281/zenodo.21462569',
                                 'input_sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()})

    def news_gatherer(self, path):
        """Translate only public URL facts in local new-discovery profiles.

        Overrides replace the new-strategy list when supplied. Ignore all
        browser, proxy, enumeration, backfill, and timezone instructions.
        No extraction or execution of the archive occurs.
        """
        path = Path(path)
        if not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError('Invalid News Gatherer ZIP')
        with ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) > 20000 or len(names) != len(set(names)):
                raise ValueError('Too many or duplicate archive entries')
            # Read the authoritative profile directory only. Development
            # scratch trees (e.g. .claude/work/.../profiles) may contain
            # stale strategies that the final overrides deliberately removed.
            groups = {}
            for name in names:
                parts = PurePosixPath(name).parts
                if (len(parts) in (2, 3) and parts[-2] == 'profiles'
                        and parts[-1].endswith('.json')
                        and all(p not in ('..', '/') and not p.startswith('.') for p in parts)):
                    groups.setdefault(str(PurePosixPath(name).parent), []).append(name)
            if 'profiles' in groups:
                profiles = groups['profiles']
            elif len(groups) == 1:
                profiles = next(iter(groups.values()))
            else:
                raise ValueError('Expected one authoritative profiles directory in the archive')
            def read_json(name):
                info = archive.getinfo(name)
                if info.file_size > 2 * 1024 * 1024:
                    raise ValueError('Oversized publisher profile')
                return json.loads(archive.read(info))
            for name in sorted(profiles):
                try:
                    profile = read_json(name)
                    if not isinstance(profile, dict):
                        continue
                    strategies = profile.get('strategies', {})
                    override_path = str(PurePosixPath(name).parent / 'overrides' / PurePosixPath(name).name)
                    if override_path in names:
                        override = read_json(override_path)
                        if isinstance(override, dict) and isinstance(override.get('strategies'), dict) and 'new' in override['strategies']:
                            strategies = override['strategies']
                    new = strategies.get('new', []) if isinstance(strategies, dict) else []
                    if not isinstance(new, list):
                        self.skipped += 1
                        continue
                    sources = [s.get('url') for s in new if isinstance(s, dict) and s.get('type') in
                               ('feed', 'news_sitemap', 'json_list', 'sitemap_poll')]
                    listings = []
                    for strategy in new:
                        if not isinstance(strategy, dict) or strategy.get('type') != 'listing_poll':
                            continue
                        urls = strategy.get('urls', [])
                        if isinstance(urls, list):
                            for url in urls:
                                try:
                                    listings.append(public_url(url))
                                except (ValueError, UnicodeError):
                                    # One malformed listing must not discard the whole profile.
                                    self.skipped += 1
                    # Preserve general news indexes and the homepage ahead
                    # of narrower sections when a profile exceeds the cap.
                    scope = urlsplit(profile.get('base_url') or '').path.strip('/').lower()
                    def listing_rank(url):
                        parsed = urlsplit(url)
                        path = parsed.path.strip('/').lower()
                        parts = path.split('/') if path else []
                        general = {'news', 'latest', 'latest-news', 'short_news',
                                   'all-news', 'butun-xeberler', 'son-xeberler'}
                        ancillary = {'privacy-policy', 'follow-us', 'live-tv', 'weather',
                                     'contact', 'contact-us', 'about-us', 'tag', 'tags',
                                     'currency', 'prayer-times', 'privacy', 'calculator'}
                        # Prefer scoped news indexes (e.g. /az/latest-news)
                        # to navigation, weather and video directories.
                        same_scope = bool(scope and (path == scope or path.startswith(scope + '/')))
                        language_prefix = len(parts) == 2 and parts[0].isascii() and parts[0].isalpha() and 2 <= len(parts[0]) <= 3
                        if parts and parts[-1] in general and (len(parts) == 1 or same_scope or language_prefix):
                            priority = 0
                        elif not parsed.query and (not path or path == scope):
                            priority = 1
                        elif any(part in ancillary for part in parts):
                            priority = 3
                        else:
                            priority = 2
                        return priority, not same_scope
                    listings.sort(key=listing_rank)
                    try:
                        reviewed = REVIEWED_LISTINGS.get(canonical_root(public_url(profile.get('base_url'))), ())
                    except (ValueError, UnicodeError):
                        reviewed = ()
                    if reviewed:
                        self.add(profile.get('base_url'), provenance='reviewed-public-listing',
                                 listings=reviewed)
                    self.add(profile.get('base_url'), sources, 'local-news-gatherer-profile',
                             listings=listings)
                except (ValueError, KeyError, TypeError, UnicodeError):
                    self.skipped += 1
        self.input_notes.append({'source': 'local-news-gatherer-profile', 'profile_count': len(profiles),
                                 'input_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                                 'note': 'Local interoperability import; source code and full profile collection not redistributed.'})

    def build(self, count):
        if not 1 <= count <= MAX_SITES:
            raise ValueError('Invalid site count')
        # Prefer an exact origin with a catalog endpoint for each publisher.
        # The engine still establishes its canonical origin using live robots.
        for origin, entry in self.entries.items():
            key = catalog_key(origin)
            old = self.queue.get(key)
            if old and (entry['sources'] or entry.get('listing_sources')) and not (self.entries[old]['sources'] or self.entries[old].get('listing_sources')) and canonical_redirect_allowed(old, origin):
                self.queue[key] = origin
        queue = list(self.queue.values())[:count]
        if len(queue) != count:
            raise ValueError(f'Only {len(queue)} distinct candidate publishers found; requested {count}')
        keys = {catalog_key(url) for url in queue}
        sites = {origin: entry for origin, entry in self.entries.items() if catalog_key(origin) in keys}
        if len(sites) > MAX_SITES:
            raise ValueError('Too many exact origins')
        return {'schema_version': 1, 'coverage': 'unverified', 'queue': queue, 'sites': sites,
                'sources': self.input_notes, 'skipped_invalid_or_out_of_scope': self.skipped}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--download', action='store_true', help='Fetch the two pinned public catalog datasets')
    parser.add_argument('--input-dir', type=Path, default=Path('data/catalog-inputs'))
    parser.add_argument('--rss-directory', type=Path)
    parser.add_argument('--domains-csv', type=Path)
    parser.add_argument('--archive', type=Path, help='Local News Gatherer source ZIP (optional)')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--count', type=int, default=1000)
    selection.add_argument('--all', action='store_true', help='Use every distinct candidate in the supplied datasets (up to 10000)')
    parser.add_argument('--no-priority', action='store_true', help='Do not add the built-in priority publishers')
    parser.add_argument('--output', type=Path, default=Path('data/publisher-catalog.json'))
    args = parser.parse_args(argv)
    try:
        if args.download:
            directory, domains = fetch_inputs(args.input_dir)
            args.rss_directory = args.rss_directory or directory
            args.domains_csv = args.domains_csv or domains
        builder = CatalogBuilder()
        if not args.no_priority:
            for root in PRIORITY:
                builder.add(root, provenance='priority-publisher')
        if args.archive:
            builder.news_gatherer(args.archive)
        if args.rss_directory:
            builder.rss_directory(args.rss_directory)
        if args.domains_csv:
            builder.domains_csv(args.domains_csv)
        payload = builder.build(min(len(builder.queue), MAX_SITES) if args.all else args.count)
        atomic_json(args.output, payload)
    except (ValueError, OSError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps({'candidate_publishers': len(payload['queue']),
        'exact_origins': len(payload['sites']),
        'publishers_with_source_hints': len({catalog_key(k) for k,v in payload['sites'].items() if v['sources']}),
        'source_hints': sum(len(v['sources']) for v in payload['sites'].values()),
        'listing_hints': sum(len(v.get('listing_sources', [])) for v in payload['sites'].values()),
        'live_verified_publishers': 0, 'coverage': 'unverified', 'output': str(args.output)}, indent=2))


if __name__ == '__main__':
    main()
