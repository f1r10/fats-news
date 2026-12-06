import json
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from fats_news.brain.store import BrainStore
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.publisher_catalog import catalog_sources, catalog_key, public_url
from fats_news.engine import NewsEngine
from tools.build_publisher_catalog import CatalogBuilder, atomic_json, git_blob
from tools.validate_publishers import connect, failure_row, load_queue, record, reduce_report, summary

ROOT = 'https://publisher.example.com/'
NOW = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)
API = ROOT + 'news/latest.json'


def test_catalog_thousand_unique_candidates(tmp_path):
    builder = CatalogBuilder()
    for i in range(1000):
        root = f'https://publisher{i}.example.com/'
        builder.add(root, [root+'rss.xml'])
        builder.add(f'https://www.publisher{i}.example.com/')
    catalog = builder.build(1000)
    path = tmp_path/'catalog.json'
    atomic_json(path, catalog)
    queue = load_queue(path)
    assert len(queue) == len({catalog_key(url) for url in queue}) == 1000
    assert catalog['coverage'] == 'unverified'
    assert len(catalog['sites']) == 2000
    assert sum(bool(v['sources']) for v in catalog['sites'].values()) == 1000
    with pytest.raises(ValueError):
        builder.build(1001)


def test_source_directory_and_csv_import(tmp_path):
    directory = tmp_path/'directory.json'
    directory.write_text(json.dumps({'CAN':[{'publication_website_uri':ROOT,'publication_rss_feed_uris':[
        {'uri':ROOT+'rss.xml'},{'uri':'https://different.example.net/feed'}, {'uri':'https://127.0.0.1/feed'}]}]}))
    csv = tmp_path/'domains.csv'
    csv.write_text('domain\nwww.publisher.example.com\nsecond.example.com\nhttps://bad.example.com/path\n')
    b = CatalogBuilder(); b.rss_directory(directory); b.domains_csv(csv)
    out = b.build(2)
    assert out['queue'] == [ROOT,'https://second.example.com/']
    assert out['sites'][ROOT]['sources'] == [ROOT+'rss.xml']
    assert out['skipped_invalid_or_out_of_scope'] == 3
    assert len(out['sources']) == 2


def test_archive_override_and_ignored_backfill(tmp_path):
    path = tmp_path/'archive.zip'
    with ZipFile(path,'w') as z:
        z.writestr('profiles/publisher.json',json.dumps({'base_url':ROOT,'strategies':{'new':[{'type':'feed','url':ROOT+'old.xml'}]}}))
        z.writestr('profiles/overrides/publisher.json',json.dumps({'strategies':{'new':[
            {'type':'json_list','url':API,'date':'publishedAt'}, {'type':'browser','url':ROOT+'browser'},
            {'type':'feed','url':'https://unrelated.example.net/rss.xml'}], 'backfill':[{'type':'feed','url':ROOT+'backfill.xml'}]}}))
    b=CatalogBuilder(); b.news_gatherer(path); c=b.build(1)
    assert c['sites'][ROOT]['sources']==[API]
    assert c['sources'][0]['profile_count']==1


@pytest.mark.parametrize('bad', ['http://127.0.0.1/rss','https://foo.local/rss','https://user:pass@example.com/rss',
                                 'https://example.com:8888/rss','file:///etc/passwd','https://example.com/rss#fragment','https://example.com/'])
def test_invalid_endpoint(bad):
    with pytest.raises(ValueError):public_url(bad,endpoint=True)


def test_policy_blocks_foreign_sources(tmp_path):
    from urllib.robotparser import RobotFileParser
    path=tmp_path/'catalog.json'
    atomic_json(path, {'schema_version':1,'sites':{ROOT:{'sources':[API,ROOT+'private/feed','https://other.example.net/rss.xml']}}})
    robots=RobotFileParser();robots.parse(['User-agent: *','Disallow: /private/'])
    policy=AccessPolicy(ROOT,robots,True)
    assert catalog_sources(policy,path=path)==[API]
    assert policy.external_source_hints==['https://other.example.net/rss.xml']
    policy.allowed=False
    assert catalog_sources(policy,path=path)==[]


def test_validation_journal_does_not_store_articles(tmp_path):
    db=connect(tmp_path/'journal.sqlite3')
    payload={'report':{'checked_at':NOW.isoformat(),'status':'provisional_results','mode':'FAST','articles':[
        {'url':ROOT+'private-title','date_status':'CONFIRMED'},{'date_status':'UNKNOWN_DATE'}],
        'incomplete':True,'coverage_status':'unverified','metrics':{'duration_ms':8,'http_requests':2,'downloaded_bytes':400},'errors':[]},'brain_saved':True}
    record(db,reduce_report(ROOT,24,payload))
    record(db,failure_row('https://second.example.com/',24,'cli_timeout',2))
    s=summary(db,[ROOT,'https://second.example.com/','https://third.example.com/'],24)
    assert s['candidate_publishers']==3 and s['attempted_publishers']==2 and s['publishers_with_confirmed_urls']==1
    assert s['publishers_remaining']==1 and not s['all_publishers_returned_confirmed_urls']
    assert not s['complete_publisher_coverage_proven']
    assert 'private-title' not in '\n'.join(db.iterdump())
    assert summary(db,[ROOT],48)['attempted_publishers']==0
    db.close()


def test_hash_of_pinned_blob():
    assert git_blob(b'')=='e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'


@pytest.mark.asyncio
async def test_catalog_json_learned_by_direct_engine(tmp_path,monkeypatch):
    path=tmp_path/'catalog.json'
    atomic_json(path, {'schema_version':1,'sites':{ROOT:{'sources':[API]}}})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG',str(path))
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nAllow: /\n')
        if req.url.path=='/':return httpx.Response(200,text='<html></html>')
        if str(req.url)==API:return httpx.Response(200,json={'collection':[{'link':ROOT+f'news/story-{i}','publishedAt':'2026-12-05T18:00:00Z','title':f'Story {i}'} for i in range(3)]})
        return httpx.Response(404)
    brain=BrainStore(tmp_path/'brain.sqlite3')
    engine=NewsEngine(brain=brain,transport=httpx.MockTransport(handler))
    result=await engine.scan(ROOT,hours=24,now=NOW)
    assert len(result.report.confirmed)==3 and result.brain_saved
    assert result.report.incomplete and result.report.coverage_status=='unverified'
    assert any(s.parser_id=='inferred_json_list' for s in result.profile.sources)
    assert calls.count(API)==1
    calls.clear()
    warm=await engine.scan(ROOT,hours=24,now=NOW)
    assert len(warm.report.confirmed)==3
    assert calls.count(API)==1
    assert not any('/news/story-' in u for u in calls)


def test_archive_listing_hints_are_bounded_and_policy_checked(tmp_path):
    path = tmp_path / 'archive.zip'
    with ZipFile(path, 'w') as archive:
        archive.writestr('profiles/site.json', json.dumps({
            'base_url': ROOT,
            'strategies': {'new': [{'type': 'listing_poll', 'urls': [ROOT + 'old']}]},
        }))
        archive.writestr('profiles/overrides/site.json', json.dumps({
            'strategies': {'new': [{'type': 'listing_poll', 'urls': [
                ROOT, 'https://[malformed', 'https://foreign.example.net/latest', ROOT + 'private/news',
                ROOT + 'latest', ROOT + 'latest', ROOT + 'world', ROOT + 'local',
                ROOT + 'sports',
            ]}]},
        }))
    builder = CatalogBuilder()
    builder.news_gatherer(path)
    payload = builder.build(1)
    assert payload['sites'][ROOT]['sources'] == []
    assert payload['sites'][ROOT]['listing_sources'] == [
        ROOT + 'latest', ROOT, ROOT + 'private/news', ROOT + 'world',
    ]
    catalog = tmp_path / 'catalog.json'
    atomic_json(catalog, payload)
    from urllib.robotparser import RobotFileParser
    robots = RobotFileParser()
    robots.parse(['User-agent: *', 'Disallow: /private/'])
    policy = AccessPolicy(ROOT, robots, True)
    assert catalog_sources(policy, path=catalog) == []
    assert catalog_sources(policy, path=catalog, listing=True) == [
        ROOT + 'latest', ROOT, ROOT + 'world',
    ]
    policy.allowed = False
    assert catalog_sources(policy, path=catalog, listing=True) == []


@pytest.mark.asyncio
async def test_catalog_listing_recovers_opaque_publisher(tmp_path, monkeypatch):
    catalog = tmp_path / 'catalog.json'
    listing = ROOT + 'custom-latest'
    article = ROOT + 'news/story-one'
    atomic_json(catalog, {'schema_version': 1, 'sites': {
        ROOT: {'sources': [], 'listing_sources': [listing]},
    }})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG', str(catalog))
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        if req.url.path == '/':
            return httpx.Response(200, text='<html><body>News</body></html>')
        if str(req.url) == listing:
            return httpx.Response(200, text='<html><body><article><h2>'
                '<a href="/news/story-one">A confirmed news story</a></h2>'
                '<time datetime="2026-12-05T18:00:00Z">18:00</time>'
                '</article><article><h2><a href="/news/story-two">Another confirmed news story</a></h2>'
                '<time datetime="2026-12-05T19:00:00Z">19:00</time>'
                '</article></body></html>', headers={'content-type': 'text/html'})
        return httpx.Response(404)

    engine = NewsEngine(brain=BrainStore(tmp_path / 'brain.sqlite3'),
                        transport=httpx.MockTransport(handler))
    result = await engine.scan(ROOT, hours=24, now=NOW)
    assert listing in calls
    assert {a.url for a in result.report.confirmed} == {article, ROOT + 'news/story-two'}
    assert result.report.coverage_status == 'unverified'


def test_archive_only_all_candidates(tmp_path):
    from tools.build_publisher_catalog import main
    archive = tmp_path / 'archive.zip'
    with ZipFile(archive, 'w') as z:
        z.writestr('profiles/site.json', json.dumps({'base_url': ROOT,
            'strategies': {'new': [{'type': 'feed', 'url': ROOT + 'rss.xml'}]}}))
        z.writestr('profiles/invalid.json', json.dumps({'base_url': 'https://bad.example.net/',
            'strategies': {'new': 123}}))
    destination = tmp_path / 'catalog.json'
    main(['--archive', str(archive), '--all', '--no-priority', '--output', str(destination)])
    payload = json.loads(destination.read_text())
    assert payload['queue'] == [ROOT]
    assert payload['sites'][ROOT]['sources'] == [ROOT + 'rss.xml']


@pytest.mark.asyncio
async def test_catalog_listing_not_starved_by_sitemap_inventory(tmp_path, monkeypatch):
    catalog = tmp_path / 'catalog.json'
    listing = ROOT + 'opaque-list'
    index = ROOT + 'sitemap.xml'
    atomic_json(catalog, {'schema_version': 1, 'sites': {
        ROOT: {'sources': [index], 'listing_sources': [listing]},
    }})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG', str(catalog))
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text=f'User-agent: *\nAllow: /\nSitemap: {index}\n')
        if req.url.path == '/':
            return httpx.Response(200, text='<html><body>News</body></html>')
        if str(req.url) == index:
            children = ''.join(f'<sitemap><loc>{ROOT}archive-{i}.xml</loc></sitemap>' for i in range(1, 25))
            return httpx.Response(200, text=f'<sitemapindex>{children}</sitemapindex>')
        if str(req.url) == listing:
            cards = ''.join(f'<article><h2><a href="/news/story-{i}">Confirmed news story {i}</a></h2>'
                            '<time datetime="2026-12-05T18:00:00Z">18:00</time></article>' for i in range(2))
            return httpx.Response(200, text=f'<html><body>{cards}</body></html>',
                                  headers={'content-type': 'text/html'})
        if req.url.path.startswith('/archive-'):
            return httpx.Response(200, text='<urlset/>')
        return httpx.Response(404)

    engine = NewsEngine(brain=BrainStore(tmp_path / 'brain.sqlite3'),
                        transport=httpx.MockTransport(handler),
                        max_source_documents=8)
    result = await engine.scan(ROOT, hours=24, now=NOW)
    assert {a.url for a in result.report.confirmed} == {ROOT+'news/story-0', ROOT+'news/story-1'}
    assert calls.count(listing) == 1
    assert all(calls.index(listing) < i for i, url in enumerate(calls) if '/archive-' in url)
    assert result.report.incomplete
    assert result.report.coverage_status == 'unverified'


@pytest.mark.parametrize('prefix', ['', 'repository-main/'])
def test_authoritative_archive_profiles_exclude_scratch_trees(tmp_path, prefix):
    path = tmp_path / 'archive.zip'
    with ZipFile(path, 'w') as archive:
        def profile(source):
            return json.dumps({'base_url': ROOT, 'strategies': {'new': [
                {'type': 'feed', 'url': ROOT + source},
            ]}})
        archive.writestr(prefix + 'profiles/site.json', profile('old.xml'))
        archive.writestr(prefix + 'profiles/overrides/site.json', json.dumps({
            'strategies': {'new': [{'type': 'feed', 'url': ROOT + 'current.xml'}]},
        }))
        archive.writestr(prefix + '.claude/work/new-sources/profiles/site.json', profile('stale.xml'))
        archive.writestr(prefix + '.claude/work/new-sources/profiles/scratch.json',
                         json.dumps({'base_url': 'https://scratch.example.net/'}))
    b = CatalogBuilder()
    b.news_gatherer(path)
    payload = b.build(1)
    assert payload['queue'] == [ROOT]
    assert payload['sites'][ROOT]['sources'] == [ROOT + 'current.xml']
    assert payload['sources'][0]['profile_count'] == 1


def test_archive_listing_prefers_general_and_homepage(tmp_path):
    path = tmp_path / 'archive.zip'
    with ZipFile(path, 'w') as archive:
        archive.writestr('profiles/site.json', json.dumps({'base_url': ROOT, 'strategies': {
            'new': [{'type': 'listing_poll', 'urls': [ROOT + f'section/{i}' for i in range(8)]
                     + [ROOT, ROOT + 'butun-xeberler']}],
        }}))
    b = CatalogBuilder()
    b.news_gatherer(path)
    assert b.build(1)['sites'][ROOT]['listing_sources'] == [
        ROOT + 'butun-xeberler', ROOT, ROOT + 'section/0', ROOT + 'section/1',
    ]


@pytest.mark.asyncio
async def test_undated_news_sitemap_recovery_uses_article_publication(tmp_path, monkeypatch):
    catalog = tmp_path / 'catalog.json'
    sitemap = ROOT + 'news-sitemap.xml'
    article = ROOT + 'news/confirmed'
    unknown = ROOT + 'news/unknown'
    atomic_json(catalog, {'schema_version': 1, 'sites': {
        ROOT: {'sources': [sitemap]},
    }})
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG', str(catalog))
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        if req.url.path == '/':
            return httpx.Response(200, text='<html><body>News</body></html>')
        if str(req.url) == sitemap:
            entries = ''.join(f'<url><loc>{u}</loc><lastmod>2026-12-05T19:00:00Z</lastmod>'
                              f'<news:news><news:title>A news article</news:title></news:news></url>'
                              for u in (article, unknown))
            return httpx.Response(200, text='<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'
                                  + entries + '</urlset>')
        if str(req.url) in (article, unknown):
            date = '"datePublished":"2026-12-05T18:00:00Z",' if str(req.url) == article else '"dateModified":"2026-12-05T18:00:00Z",'
            return httpx.Response(200, text='<html><head><script type="application/ld+json">'
                '{"@context":"https://schema.org","@type":"NewsArticle",'
                + date + '"headline":"A news article","url":"' + str(req.url)
                + '"}</script></head><body><h1>A news article</h1></body></html>')
        return httpx.Response(404)

    engine = NewsEngine(brain=BrainStore(tmp_path / 'brain.sqlite3'),
                        transport=httpx.MockTransport(handler))
    result = await engine.scan(ROOT, hours=24, now=NOW)
    assert article in calls and unknown in calls
    assert {a.url for a in result.report.confirmed} == {article}
    assert result.report.coverage_status == 'unverified'
    assert any(a.url == unknown and a.published_at is None for a in result.report.articles)


def test_scoped_news_listing_beats_navigation(tmp_path):
    path = tmp_path / 'archive.zip'
    with ZipFile(path, 'w') as archive:
        archive.writestr('profiles/site.json', json.dumps({'base_url': ROOT+'az', 'strategies': {
            'new': [{'type': 'listing_poll', 'urls': [ROOT+'fa', ROOT+'az',
                ROOT+'en', ROOT+'fa/live-tv', ROOT+'fa/latest-news',
                ROOT+'az/live-tv', ROOT+'az/latest-news', ROOT+'en/latest-news']}],
        }}))
    b = CatalogBuilder()
    b.news_gatherer(path)
    assert b.build(1)['sites'][ROOT]['listing_sources'] == [
        ROOT+'az/latest-news', ROOT+'fa/latest-news', ROOT+'en/latest-news', ROOT+'az',
    ]
