#!/usr/bin/env python3
"""Bounded per-publisher recovery. Only activate an observed successful snapshot.

These are candidate URLs and a separately verified schema, not promises of access.
Never change user agents, proxy routes, robots checks, or publisher link scope.
"""
import argparse
import asyncio
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from fats_news.discovery.alternative_sources import (
    lookup_index, scan_approved_feeds,
)
from fats_news.discovery.structured_lists import load_json_lists
from fats_news.discovery.publisher_catalog import MAX_CATALOG_BYTES, MAX_HINTS, load_catalog
from fats_news.discovery.canonical import canonical_root

XINHUA_EN = 'https://english.news.cn/'
XINHUA_DESCRIPTOR = {
    'url': XINHUA_EN + 'list/ds_a950c54446a0421f9b94c0b053efdf33.json',
    'items_path': ['datasource'], 'url_path': ['publishUrl'],
    'published_path': ['publishTime'], 'title_path': ['title'],
    'timestamp_unit': 'text',
}

# URL facts: supplied archive and publisher documents, not copied crawler code.
STRATEGIES = {
    'english.news.cn': {
        'target': XINHUA_EN, 'json': [XINHUA_DESCRIPTOR],
        'feeds': [], 'hints': [XINHUA_DESCRIPTOR['url']],
        'note': 'Archive override: English edition JSON. Naive publishTime: use Asia/Shanghai only after operator verifies timezone; otherwise unknown. Not Chinese edition.',
    },
    'apa.az': {
        'target': 'https://apa.az/', 'feeds': ['https://apa.az/rss'],
        'hints': ['https://apa.az/sitemap_az.xml', 'https://apa.az/rss'],
        'note': 'RSS candidate; sitemap_az.xml is a bare URL listed in the published robots document. Ordinary lastmod is not publication evidence. Archive en.apa.az is a different edition.',
    },
    'azertag.az': {
        'target': 'https://azertag.az/', 'feeds': ['https://azertag.az/rss'],
        'hints': ['https://azertag.az/media/website-social/sitemaps/sitemap_az.xml', 'https://azertag.az/rss'],
        'note': 'Azerbaijani RSS candidate; AZ sitemap named in archive. Archive /en/rss and sitemap_en.xml are English only. Stop on access challenge.',
    },
    'elpais.com': {
        'target': 'https://elpais.com/', 'feeds': [
            'https://feeds.elpais.com/mrss-s/pages/ep/site/elpais.com/portada',
            'https://feeds.elpais.com/mrss-s/pages/ep/site/elpais.com/section/ultimas-noticias/portada',
        ], 'hints': [],
        'note': 'Official Spanish RSS directory. External feed origin needs explicit approval and its own robots check. Previously HTTP 403; not a new working source. English archive profile is separate.',
    },
    'news.cn': {
        'target': 'https://www.news.cn/', 'feeds': [
            'https://www.xinhuanet.com/politics/news_politics.xml',
            'https://www.xinhuanet.com/world/news_world.xml',
        ], 'hints': [],
        'note': 'Publisher legacy RSS directory lists HTTP endpoints; these HTTPS variants are unverified candidates, external origin. Only links actually on news.cn/www.news.cn count. No English edition substitution. Stop if unavailable.',
    },
    'reuters.com': {
        'target': 'https://www.reuters.com/', 'feeds': [], 'hints': [],
        'note': 'Reuters robots.txt restricts general automated access; archive sitemap is known but not an authorized feed. No direct probe. Independent index or permission/licensed endpoint only; index observations not publication dates.',
        'restricted_archive_source': 'https://www.reuters.com/arc/outboundfeeds/news-sitemap/?outputType=xml',
    },
    'en.apa.az': {
        'target': 'https://en.apa.az/', 'feeds': ['https://en.apa.az/rss'], 'hints': [],
        'note': 'Archive English APA RSS; do not substitute for apa.az.',
    },
    'english.elpais.com': {
        'target': 'https://english.elpais.com/', 'feeds': ['https://feeds.elpais.com/mrss-s/pages/ep/site/english.elpais.com/portada', 'https://english.elpais.com/sitemaps/news.xml'], 'hints': ['https://english.elpais.com/sitemaps/news.xml'],
        'note': 'Archive English EL PAIS profile; not a result for Spanish elpais.com.',
    },
}


def atomic_write(path, data, cap):
    path = Path(path)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode()
    if len(raw) > cap:
        raise ValueError('Configuration exceeds size cap')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_mapping(path, cap=256 * 1024):
    path = Path(path)
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > cap:
        raise ValueError(f'Invalid config: {path}')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'Not a mapping: {path}')
    return data


def descriptors(profile, confirm_timezone=False):
    out = [dict(x) for x in profile.get('json', [])]
    if confirm_timezone and profile['target'] == XINHUA_EN:
        for entry in out:
            entry['publication_timezone'] = 'Asia/Shanghai'
    return out


def load_descriptors(target, rows):
    # Reuse the production descriptor validator without modifying local config.
    if not rows:
        return []
    with tempfile.TemporaryDirectory() as td:
        path = Path(td)/'sources.json'
        atomic_write(path, {canonical_root(target): rows}, 256*1024)
        key = 'FAST_NEWS_PUBLISHER_JSON_FILE'
        old = os.environ.get(key)
        os.environ[key] = str(path)
        try:
            return load_json_lists(target)
        finally:
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def config_entries(path, target, entries, *, is_json=False):
    data = read_mapping(path)
    origins = [canonical_root(target)]
    # Do not silently use one host's configuration for a different edition.
    if target.startswith('https://www.'):
        origins.append('https://' + target[len('https://www.'):])
    for origin in origins:
        previous = data.setdefault(origin, [])
        if not isinstance(previous, list):
            raise ValueError('Invalid existing profile')
        for entry in entries:
            if is_json and any(x.get('url') == entry['url'] and x != entry for x in previous if isinstance(x, dict)):
                raise ValueError('Existing endpoint mapping differs; review manually instead of overwriting')
            if entry not in previous:
                previous.append(entry)
        if len(previous) > 32:
            raise ValueError('Profile endpoint cap exceeded')
    return data


def can_activate(report, expected):
    return (report.status == 'feed_results' and bool(report.confirmed)
            and report.counts.get('UNKNOWN_DATE', 0) == 0
            and set(expected) == set(report.executed_sources))


def activate(profile, rows, report):
    expected = [*profile['feeds'], *(row['url'] for row in rows)]
    if not can_activate(report, expected):
        return False
    pending = []
    for name, default, entries, is_json in [
        ('FAST_NEWS_PUBLISHER_FEEDS_FILE','data/publisher-feeds.json',profile['feeds'],False),
        ('FAST_NEWS_PUBLISHER_JSON_FILE','data/publisher-json-sources.json',rows,True),
    ]:
        if entries:
            path = Path(os.getenv(name, default))
            data = config_entries(path, profile['target'], entries, is_json=is_json)
            if len((json.dumps(data, ensure_ascii=False, indent=2)+'\n').encode()) > 256*1024:
                raise ValueError('Profile config exceeds cap')
            pending.append((path, data))
    for path, data in pending:
        atomic_write(path, data, 256*1024)
    return True


def install_hints(profile):
    path = Path(os.getenv('FAST_NEWS_PUBLISHER_CATALOG','data/publisher-catalog.json'))
    data = read_mapping(path, MAX_CATALOG_BYTES)
    if not data:
        data = {'schema_version':1,'coverage':'unverified','queue':[], 'sites':{}}
    else:
        load_catalog(path)
    key = canonical_root(profile['target'])
    entry = data['sites'].setdefault(key, {'sources':[], 'provenance':[]})
    values = entry['sources']
    for hint in profile['hints']:
        if canonical_root(hint) != key:
            raise ValueError('Catalog hints must stay on the exact origin')
        if hint not in values:
            values.append(hint)
    if len(values) > MAX_HINTS:
        raise ValueError('Existing profile plus new hints exceeds catalog limit')
    provenance = entry.setdefault('provenance', [])
    if 'operator-reviewed-recovery' not in provenance:
        provenance.append('operator-reviewed-recovery')
    atomic_write(path, data, MAX_CATALOG_BYTES)


async def run(profile, args):
    target = profile['target']
    if args.index:
        result = await lookup_index(target, args.hours)
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2, default=str))
        return 0 if result.articles else 2
    rows = descriptors(profile, args.confirm_timezone)
    if not profile['feeds'] and not rows:
        print('No approved structured route in this profile. Use --index if authorized, or obtain a publisher-approved endpoint.')
        return 2
    result = await scan_approved_feeds(target,args.hours,profile['feeds'],json_lists=load_descriptors(target,rows),
        max_requests=12,max_total_bytes=20*1024*1024,max_elapsed_seconds=30,max_source_documents=4)
    print(json.dumps({'target':target,'status':result.status,'counts':result.counts,'metrics':asdict(result.metrics),
                      'executed_sources':result.executed_sources,'warnings':result.errors,
                      'coverage':'unverified','samples':[{'url':a.url,'published_at':a.published_at} for a in result.confirmed[:5]]},
                     ensure_ascii=False,indent=2,default=str))
    if args.save:
        saved = activate(profile, rows, result)
        print('Automatic profile saved:',saved)
        if not saved:
            print('No config changed: all selected sources must execute; the combined result must contain confirmed URLs and no unknown dates.')
    return 0 if result.confirmed else 2


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--site', choices=STRATEGIES)
    p.add_argument('--hours', type=int, default=24)
    p.add_argument('--confirm-authorized', action='store_true')
    p.add_argument('--confirm-timezone', action='store_true', help='Confirm English Xinhua naive publishTime is China local time')
    p.add_argument('--save',action='store_true',help='Activate only a successful structured snapshot; no Brain writes')
    p.add_argument('--index',action='store_true',help='Use independent GDELT lookup, not publisher scraping')
    p.add_argument('--hints',action='store_true',help='Only install same-origin catalog hints, no network requests')
    args = p.parse_args(argv)
    if args.site is None:
        print(json.dumps(STRATEGIES,indent=2,ensure_ascii=False))
        return 0
    if not 1 <= args.hours <= 720 or (args.index and (args.save or args.hints)) or (args.hints and args.save):
        p.error('Invalid recovery options')
    profile = STRATEGIES[args.site]
    print(profile['note'],flush=True)
    if args.hints:
        if not profile['hints']:
            p.error('No safe same-origin catalog hints in this profile')
        install_hints(profile)
        print('Catalog hints saved; no network request and no authorization granted.')
        return 0
    if not args.confirm_authorized:
        p.error('Confirm authorization for the selected source(s) before requesting them')
    return asyncio.run(run(profile,args))


if __name__ == '__main__':
    raise SystemExit(main())
