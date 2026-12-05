import json
from datetime import datetime, timezone

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.engine import NewsEngine
from fats_news.discovery.federation import validate_external_roots
from fats_news.core.models import ScanMode

ROOT = 'https://publisher.example/'
EXTERNAL = 'https://feeds.example.net/'
FEED = EXTERNAL + 'news.xml'
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def rss(name, next_url=None, include_foreign=False):
    next_link = f'<atom:link rel="next" href="{next_url}"/>' if next_url else ''
    items = f'<item><title>{name}</title><link>{ROOT}{name}</link><pubDate>Sat, 05 Dec 2026 11:00:00 GMT</pubDate></item>'
    if include_foreign:
        items += f'<item><title>Foreign</title><link>{EXTERNAL}not-a-publisher-article</link><pubDate>Sat, 05 Dec 2026 11:00:00 GMT</pubDate></item>'
    return f'<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>News</title>{next_link}{items}</channel></rss>'


class Publisher:
    def __init__(self):
        self.calls = []
        self.denied = False
        self.redirect = False
        self.external_429 = False
        self.cross_next = False

    async def handler(self, request):
        url = str(request.url)
        self.calls.append(url)
        if url == ROOT + 'robots.txt':
            return httpx.Response(200, text='User-agent: *\nDisallow:\n')
        if url == ROOT:
            return httpx.Response(200, text=f'<html><head><link rel="alternate" type="application/rss+xml" href="{ROOT}rss.xml"><link rel="alternate" type="application/rss+xml" href="{FEED}"></head></html>')
        if url == ROOT + 'rss.xml':
            return httpx.Response(200, text=rss('local'))
        if url == EXTERNAL + 'robots.txt':
            return httpx.Response(200, text='User-agent: *\nDisallow: /\n' if self.denied else 'User-agent: *\nDisallow:\n')
        if url == FEED:
            if self.external_429:
                return httpx.Response(429, headers={'Retry-After':'60'})
            if self.redirect:
                return httpx.Response(302, headers={'Location':'https://unapproved.example/feed.xml'})
            return httpx.Response(200, text=rss('remote1', 'https://unapproved.example/page2.xml' if self.cross_next else EXTERNAL+'page2.xml', True))
        if url == EXTERNAL + 'page2.xml':
            return httpx.Response(200, text=rss('remote2'))
        return httpx.Response(404)

    def engine(self, tmp_path):
        return NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(self.handler))


def allow(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_AUTHORIZED_SOURCES', json.dumps({ROOT:[FEED]}))


@pytest.mark.asyncio
async def test_approved_federation_cold_fast_and_revocation(tmp_path, monkeypatch):
    site = Publisher()
    allow(monkeypatch)
    engine = site.engine(tmp_path)
    cold = await engine.scan(ROOT, now=NOW)
    assert {a.url for a in cold.report.confirmed} == {ROOT+'local',ROOT+'remote1',ROOT+'remote2'}
    assert cold.brain_saved, cold.report.errors
    profile = engine.brain.load(ROOT)
    assert profile.authorized_source_roots == (FEED,)
    assert FEED in {s.url for s in profile.primary_sources}
    assert EXTERNAL+'page2.xml' not in {s.url for s in profile.sources}
    site.calls.clear()
    fast = await site.engine(tmp_path).scan(ROOT, now=NOW)
    assert fast.report.mode == ScanMode.FAST, fast.reasons
    assert {a.url for a in fast.report.confirmed} == {a.url for a in cold.report.confirmed}
    assert EXTERNAL+'robots.txt' in site.calls and site.calls.index(EXTERNAL+'robots.txt') < site.calls.index(FEED)
    monkeypatch.delenv('FAST_NEWS_AUTHORIZED_SOURCES')
    site.calls.clear()
    revoked = await site.engine(tmp_path).scan(ROOT, now=NOW)
    assert {a.url for a in revoked.report.confirmed} == {ROOT+'local'}
    assert not any(u.startswith(EXTERNAL) for u in site.calls)
    assert revoked.brain_saved, revoked.report.errors
    assert engine.brain.load(ROOT).authorized_source_roots == ()


@pytest.mark.asyncio
async def test_advertisement_not_implicit_authorization(tmp_path, monkeypatch):
    monkeypatch.delenv('FAST_NEWS_AUTHORIZED_SOURCES', raising=False)
    site = Publisher()
    result = await site.engine(tmp_path).scan(ROOT, now=NOW)
    assert {a.url for a in result.report.confirmed} == {ROOT+'local'}
    assert not any(u.startswith(EXTERNAL) for u in site.calls)
    assert result.report.external_source_hints == [FEED]


@pytest.mark.asyncio
async def test_external_robots_revocation_preserves_brain(tmp_path, monkeypatch):
    allow(monkeypatch)
    site = Publisher()
    engine = site.engine(tmp_path)
    initial = await engine.scan(ROOT, now=NOW)
    assert initial.brain_saved
    old = engine.brain.load(ROOT)
    site.calls.clear()
    site.denied = True
    result = await engine.scan(ROOT, now=NOW)
    assert result.report.incomplete
    assert not result.brain_saved
    assert FEED not in site.calls
    assert engine.brain.load(ROOT) == old


@pytest.mark.asyncio
@pytest.mark.parametrize('redirect,cross_next', [(True,False),(False,True)])
async def test_external_cross_origin_navigation_blocked(tmp_path, monkeypatch, redirect, cross_next):
    allow(monkeypatch)
    site = Publisher()
    site.redirect = redirect
    site.cross_next = cross_next
    result = await site.engine(tmp_path).scan(ROOT, now=NOW)
    assert result.report.incomplete
    assert not any('unapproved.example' in u for u in site.calls)


@pytest.mark.parametrize('url', ['http://feeds.example.net/rss','https://user@feeds.example.net/rss','https://feeds.example.net:444/rss','https://feeds.example.net/rss#x',ROOT+'rss.xml','https://feeds.example.net/'])
def test_invalid_approval(url):
    with pytest.raises(ValueError):
        validate_external_roots(ROOT,[url])


@pytest.mark.asyncio
async def test_external_robots_redirect_does_not_contact_alias(tmp_path, monkeypatch):
    allow(monkeypatch)
    site = Publisher()
    async def handler(request):
        if str(request.url) == EXTERNAL+'robots.txt':
            site.calls.append(str(request.url))
            return httpx.Response(301, headers={'Location':'https://www.feeds.example.net/robots.txt'})
        return await site.handler(request)
    engine = NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(handler))
    result = await engine.scan(ROOT, now=NOW)
    assert result.report.incomplete and not result.brain_saved
    assert not any('www.feeds.example.net' in u for u in site.calls)
    assert FEED not in site.calls


@pytest.mark.asyncio
async def test_external_rate_limit_is_not_learned(tmp_path, monkeypatch):
    allow(monkeypatch)
    site = Publisher()
    engine = site.engine(tmp_path)
    assert (await engine.scan(ROOT, now=NOW)).brain_saved
    old = engine.brain.load(ROOT)
    site.external_429 = True
    result = await engine.scan(ROOT, now=NOW)
    assert result.report.status == 'rate_limited'
    assert result.report.incomplete and not result.brain_saved
    assert engine.brain.load(ROOT) == old


@pytest.mark.asyncio
async def test_external_index_and_news_sitemap_survive_restart(tmp_path, monkeypatch):
    index = EXTERNAL+'sitemap-index.xml'
    child = EXTERNAL+'news-child.xml'
    monkeypatch.setenv('FAST_NEWS_AUTHORIZED_SOURCES', json.dumps({ROOT:[index]}))
    site = Publisher()
    async def handler(request):
        url = str(request.url)
        if url == index:
            site.calls.append(url)
            return httpx.Response(200, text=f'<sitemapindex><sitemap><loc>{child}</loc></sitemap></sitemapindex>')
        if url == child:
            site.calls.append(url)
            return httpx.Response(200, text=f'<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url><loc>{ROOT}map-news</loc><news:news><news:publication_date>2026-12-05T11:00:00Z</news:publication_date><news:title>News</news:title></news:news></url></urlset>')
        return await site.handler(request)
    def engine():
        return NewsEngine(brain=BrainStore(tmp_path/'brain.sqlite3'), transport=httpx.MockTransport(handler))
    first = await engine().scan(ROOT, now=NOW)
    assert first.brain_saved, first.report.errors
    assert {a.url for a in first.report.confirmed} == {ROOT+'local',ROOT+'map-news'}
    next_scan = await engine().scan(ROOT, now=NOW)
    assert next_scan.report.mode == ScanMode.FAST, next_scan.reasons
    assert next_scan.brain_saved, next_scan.report.errors
    assert {a.url for a in next_scan.report.confirmed} == {ROOT+'local',ROOT+'map-news'}
    assert index in engine().brain.load(ROOT).authorized_source_roots


@pytest.mark.asyncio
async def test_approval_change_replaces_old_sources(tmp_path, monkeypatch):
    allow(monkeypatch)
    site = Publisher()
    engine = site.engine(tmp_path)
    assert (await engine.scan(ROOT, now=NOW)).brain_saved
    new_root = EXTERNAL+'page2.xml'
    monkeypatch.setenv('FAST_NEWS_AUTHORIZED_SOURCES', json.dumps({ROOT:[new_root]}))
    site.calls.clear()
    result = await engine.scan(ROOT, now=NOW)
    assert result.brain_saved, result.report.errors
    assert FEED not in site.calls
    assert {a.url for a in result.report.confirmed} == {ROOT+'local',ROOT+'remote2'}
    assert engine.brain.load(ROOT).authorized_source_roots == (new_root,)
