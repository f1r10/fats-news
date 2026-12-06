import json
from datetime import datetime, timezone
from urllib.parse import parse_qs
import httpx
import pytest
from fats_news.discovery.alternative_sources import (
    lookup_index, parse_index_payload, approved_feeds, scan_approved_feeds,
    publisher_host, INDEX_ORIGIN,
)
from fats_news.core.models import ScanMode, DateStatus

NOW = datetime(2026, 12, 5, 18, 30, tzinfo=timezone.utc)
TARGET = 'https://www.publisher.test/'
GOOD = 'https://www.publisher.test/news/1'
FEED = 'https://feeds.publisher.test/latest.xml'

def row(url=GOOD, stamp='20261205T180000Z', title='Example headline'):
    return {'url':url, 'title':title, 'seendate':stamp, 'domain':'publisher.test'}

@pytest.mark.parametrize('bad', ['https://localhost/', 'https://127.0.0.1/', 'https://public.test:444/', 'https://user:pass@public.test/'])
def test_invalid_publisher(bad):
    with pytest.raises(ValueError):
        publisher_host(bad)

def test_index_filters_scope_date_and_duplicates():
    raw = {'articles': [row(), row(stamp='20261205T181000Z'), row('https://publisher.test/news/2'),
                        row('https://evilpublisher.test/news'), row('https://publisher.test.evil.test/news'),
                        row('https://a.publisher.test/news'), row('https://www.publisher.test:444/news'),
                        row('https://user@www.publisher.test/news'), row('javascript:alert(1)'),
                        row(stamp='20261204T180000Z'), row(stamp='20261205T183001Z'), row(stamp='bad'),
                        row('https://www.publisher.test/'), None]}
    found, total, rejected = parse_index_payload(raw, 'www.publisher.test', NOW, 24)
    assert total == 14 and rejected == 12
    assert {a['url'] for a in found} == {GOOD, 'https://publisher.test/news/2'}
    assert found[0]['seen_at'] == '2026-12-05T18:10:00+00:00'
    assert all(a['published_at'] is None and a['date_status']=='INDEX_DISCOVERED' for a in found)
    assert parse_index_payload(raw, 'www.publisher.test', NOW, 24, [GOOD])[0][0]['url'].endswith('/2')

def test_bad_index_schema_is_not_empty_success():
    with pytest.raises(ValueError):
        parse_index_payload({'error':'provider error'}, 'www.publisher.test', NOW, 24)

@pytest.mark.asyncio
async def test_index_only_never_contacts_publisher_and_uses_fixed_window():
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.url.host == 'api.gdeltproject.org'
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        q=dict(req.url.params)
        assert q['query']=='domain:publisher.test' and q['startdatetime']=='20261204183000' and q['enddatetime']=='20261205183000'
        return httpx.Response(200, json={'articles':[row()]})
    result=await lookup_index(TARGET, 24, now=NOW, transport=httpx.MockTransport(handler))
    assert result.status=='index_results' and result.matched_count==1 and result.incomplete
    assert len(calls)==2 and result.metrics.http_requests==2

@pytest.mark.asyncio
async def test_index_robots_denial_stops_lookup():
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, text='User-agent: *\nDisallow: /\n')
    r=await lookup_index(TARGET,24,now=NOW,transport=httpx.MockTransport(handler))
    assert r.status=='index_policy_blocked' and calls==['/robots.txt']

@pytest.mark.asyncio
async def test_index_redirect_never_follows_article():
    calls=[]
    def handler(req):
        calls.append(req.url.host)
        if req.url.path=='/robots.txt': return httpx.Response(404)
        return httpx.Response(302, headers={'location': GOOD})
    r=await lookup_index(TARGET,24,now=NOW,transport=httpx.MockTransport(handler))
    assert r.status=='index_unavailable' and calls==['api.gdeltproject.org']*2

@pytest.mark.asyncio
async def test_index_429_no_retry():
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt': return httpx.Response(404)
        return httpx.Response(429, headers={'retry-after':'120'})
    r=await lookup_index(TARGET,24,now=NOW,transport=httpx.MockTransport(handler))
    assert r.status=='index_rate_limited' and len(calls)==2

@pytest.mark.asyncio
async def test_index_cap_and_budget():
    def handler(req):
        if req.url.path=='/robots.txt': return httpx.Response(404)
        return httpx.Response(200,json={'articles':[row(f'https://www.publisher.test/news/{i}') for i in range(250)]})
    r=await lookup_index(TARGET,24,now=NOW,transport=httpx.MockTransport(handler))
    assert r.capped and r.matched_count==250 and r.incomplete
    r=await lookup_index(TARGET,24,now=NOW,max_requests=1,transport=httpx.MockTransport(handler))
    assert not r.articles and r.metrics.http_requests==1

def test_explicit_config_exact_origin(tmp_path,monkeypatch):
    f=tmp_path/'feeds.json'; f.write_text(json.dumps({TARGET:[FEED]})); monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE',str(f))
    assert approved_feeds(TARGET)==[FEED]
    with pytest.raises(ValueError): approved_feeds('https://other.test/')
    with pytest.raises(ValueError): approved_feeds(TARGET,['http://feeds.publisher.test/rss'])
    with pytest.raises(ValueError): approved_feeds(TARGET,['https://127.0.0.1/rss'])


def rss(url=GOOD,date='Sat, 05 Dec 2026 18:00:00 GMT', *, next_link=False):
    return f'<rss version="2.0"><channel><title>Official feed</title>{"<link rel=\"next\" href=\"https://feeds.publisher.test/page2\"/>" if next_link else ""}<item><title>News</title><link>{url}</link><pubDate>{date}</pubDate></item></channel></rss>'

@pytest.mark.asyncio
async def test_approved_feed_confirms_only_explicit_date_without_article_download():
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        assert req.url.host=='feeds.publisher.test'
        if req.url.path=='/robots.txt': return httpx.Response(404)
        return httpx.Response(200,text=rss(next_link=True))
    report=await scan_approved_feeds(TARGET,24,[FEED],now=NOW,transport=httpx.MockTransport(handler))
    assert report.mode==ScanMode.FEEDS and report.incomplete and report.coverage_status=='unverified'
    assert len(report.confirmed)==1 and report.confirmed[0].url==GOOD
    assert report.confirmed[0].metadata['source_document']==FEED
    assert calls==['https://feeds.publisher.test/robots.txt',FEED]
    assert any('additional feed pages' in e for e in report.errors)

@pytest.mark.asyncio
async def test_feed_conflict_remains_unknown_and_external_article_dropped():
    def handler(req):
        if req.url.path=='/robots.txt': return httpx.Response(404)
        if req.url.path=='/other.xml': return httpx.Response(200,text=rss('https://unrelated.test/news'))
        return httpx.Response(200,text=rss(date='Sat, 05 Dec 2026 18:05:00 GMT' if req.url.path=='/second.xml' else 'Sat, 05 Dec 2026 18:00:00 GMT'))
    report=await scan_approved_feeds(TARGET,24,[FEED,'https://feeds.publisher.test/second.xml','https://feeds.publisher.test/other.xml'],now=NOW,transport=httpx.MockTransport(handler))
    assert not report.confirmed and len(report.articles)==1
    assert report.articles[0].date_status==DateStatus.UNKNOWN_DATE

@pytest.mark.asyncio
async def test_feed_403_stops_same_origin():
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt': return httpx.Response(404)
        return httpx.Response(403)
    r=await scan_approved_feeds(TARGET,24,[FEED,'https://feeds.publisher.test/second.xml'],now=NOW,transport=httpx.MockTransport(handler))
    assert r.status=='feed_unavailable' and calls==['/robots.txt','/latest.xml']

@pytest.mark.asyncio
async def test_feed_robots_denial():
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200,text='User-agent: *\nDisallow: /\n')
    r=await scan_approved_feeds(TARGET,24,[FEED],now=NOW,transport=httpx.MockTransport(handler))
    assert r.status=='feed_unavailable' and calls==['/robots.txt']


def test_index_title_removes_terminal_control_sequences():
    found, _, _ = parse_index_payload({'articles':[row(title='A\x1b[31m headline\u202e')]}, 'www.publisher.test', NOW,24)
    assert '\x1b' not in found[0]['title'] and '\u202e' not in found[0]['title']


def test_cli_index_only_no_brain_and_distinct_json(monkeypatch, capsys):
    import sys
    import importlib
    cli=importlib.import_module('fats_news.main')
    from fats_news.discovery.alternative_sources import IndexLookup
    def no_engine(*args, **kwargs):
        pytest.fail('Direct engine must not be constructed in index-only mode')
    async def lookup(target,hours,**kwargs):
        return IndexLookup(target,NOW,hours,status='index_results',matched_count=1,articles=[{
            'url':GOOD,'title':'Example','published_at':None,'seen_at':NOW.isoformat(),
            'date_status':'INDEX_DISCOVERED'}])
    monkeypatch.setattr(cli,'NewsEngine',no_engine)
    monkeypatch.setattr(cli,'BrainStore',no_engine)
    monkeypatch.setattr(cli,'lookup_index',lookup)
    monkeypatch.setattr(sys,'argv',['fast-news',TARGET,'--index-only','--json'])
    cli.main()
    payload=json.loads(capsys.readouterr().out)
    assert payload['report']['mode']=='INDEX' and payload['report']['articles']==[]
    assert payload['index']['articles'][0]['date_status']=='INDEX_DISCOVERED' and not payload['brain_saved']


@pytest.mark.parametrize('incomplete,expected',[(True,True),(False,False)])
def test_cli_fallback_does_not_change_direct_results(monkeypatch,capsys,incomplete,expected):
    import sys
    import importlib
    from fats_news.engine import EngineResult
    from fats_news.brain.planner import ExecutionPlan
    from fats_news.core.models import DiscoveryReport, Article
    from fats_news.discovery.alternative_sources import IndexLookup
    cli=importlib.import_module('fats_news.main')
    calls=[]
    report=DiscoveryReport(TARGET,NOW,24,incomplete=incomplete,articles=[Article(GOOD,published_at=NOW,date_status=DateStatus.CONFIRMED)])
    class Engine:
        def __init__(self,**kwargs): pass
        async def scan(self,*args,**kwargs):
            return EngineResult(report,ExecutionPlan(ScanMode.COLD),brain_saved=True)
    async def lookup(target,hours,**kwargs):
        assert kwargs['exclude']==[GOOD] and kwargs['now']==NOW
        calls.append(target)
        return IndexLookup(target,NOW,hours,status='index_empty')
    monkeypatch.setattr(cli,'NewsEngine',Engine)
    monkeypatch.setattr(cli,'lookup_index',lookup)
    monkeypatch.setattr(sys,'argv',['fast-news',TARGET,'--index-fallback','--json'])
    cli.main()
    data=json.loads(capsys.readouterr().out)
    assert bool(calls)==expected and ('index' in data)==expected
    assert data['report']['articles'][0]['date_status']=='CONFIRMED' and data['brain_saved']
    assert data['report']['incomplete']==incomplete


def test_web_adapter_preserves_index_separation(monkeypatch):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    file=Path(__file__).resolve().parents[1]/'fast-news-web/app.py'
    spec=importlib.util.spec_from_file_location('fast_news_web_adapter',file)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    calls=[]
    def fake_run(args,**kwargs):
        calls.append(args)
        assert '--index-only' in args
        assert kwargs['env']['FAST_NEWS_BRAIN_DB']
        return SimpleNamespace(returncode=0,stdout=json.dumps({'report':{'articles':[], 'mode':'INDEX','status':'index_only','incomplete':True,'coverage_status':'unverified','metrics':{},'errors':[]},'brain_saved':False,'index':{'articles':[{'url':GOOD,'published_at':None,'seen_at':NOW.isoformat(),'date_status':'INDEX_DISCOVERED'}]}}),stderr='')
    monkeypatch.setattr(module.subprocess,'run',fake_run)
    result=module.scan(TARGET,24,'index')
    assert result['articles']==[] and len(result['index']['articles'])==1 and not result['saved'] and len(calls)==1


def test_automatic_config_missing_or_unmapped(tmp_path, monkeypatch):
    p = tmp_path / 'feeds.json'
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE', str(p))
    assert approved_feeds(TARGET, optional=True) == []
    p.write_text(json.dumps({'https://other.test/': [FEED]}))
    assert approved_feeds(TARGET, optional=True) == []
    p.write_text(json.dumps({TARGET: []}))
    with pytest.raises(ValueError):
        approved_feeds(TARGET, optional=True)


@pytest.mark.parametrize('flags,use_feed', [([], True), (['--direct-only'], False), (['--cold'], False), (['--audit'], False)])
def test_cli_automatic_routing(monkeypatch, tmp_path, capsys, flags, use_feed):
    import sys
    import importlib
    from fats_news.engine import EngineResult
    from fats_news.brain.planner import ExecutionPlan
    from fats_news.core.models import DiscoveryReport
    cli = importlib.import_module('fats_news.main')
    p = tmp_path / 'feeds.json'
    p.write_text(json.dumps({TARGET: [FEED]}))
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE', str(p))
    calls = []
    async def feeds(target, hours, endpoints, **kwargs):
        assert endpoints == [FEED]
        calls.append('feeds')
        return DiscoveryReport(target, NOW, hours, mode=ScanMode.FEEDS, status='feed_unavailable', incomplete=True)
    class Engine:
        def __init__(self, **kwargs): pass
        async def scan(self, target, hours, **kwargs):
            calls.append('direct')
            return EngineResult(DiscoveryReport(target, NOW, hours), ExecutionPlan(ScanMode.COLD))
    monkeypatch.setattr(cli, 'NewsEngine', Engine)
    monkeypatch.setattr(cli, 'scan_approved_feeds', feeds)
    monkeypatch.setattr(sys, 'argv', ['fast-news', TARGET, '--json', *flags])
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert calls == (['feeds'] if use_feed else ['direct'])
    if use_feed:
        assert result['report']['status'] == 'feed_unavailable' and not result['brain_saved']


@pytest.mark.asyncio
async def test_masrawy_feed_local_clock_end_to_end_with_configured_timezone(monkeypatch):
    target="https://www.masrawy.com/"
    feed_url=target+"rss/feed/35/egypt"
    article_url=target+"news/news_egypt/details/2026/12/6/3090069/story"
    now=datetime(2026,12,6,20,4,tzinfo=timezone.utc)
    monkeypatch.setenv("FAST_NEWS_SITE_TIMEZONES",'{"www.masrawy.com":"Africa/Cairo"}')
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        assert str(req.url)==feed_url
        return httpx.Response(200,text=f"<rss><channel><item><link>{article_url}</link><title>Story</title><pubdate>12/6/2026 9:42:47 PM</pubdate></item></channel></rss>")
    report=await scan_approved_feeds(target,24,[feed_url],now=now,transport=httpx.MockTransport(handler))
    assert len(report.confirmed)==1
    assert report.metrics.http_requests==2
    assert report.confirmed[0].published_at==datetime(2026,12,6,19,42,47,tzinfo=timezone.utc)
    assert report.incomplete and report.coverage_status=="unverified"


@pytest.mark.asyncio
async def test_feed_directory_preserves_results_and_stops_on_429():
    target="https://publisher.test/"
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><a href="/rss">RSS</a></html>')
        if req.url.path=="/rss":
            return httpx.Response(200,text='<html><a href="/rss/feed/1/news">One</a><a href="/rss/feed/2/news">Two</a><a href="/rss/feed/3/news">Three</a></html>')
        if req.url.path=="/rss/feed/1/news":
            return httpx.Response(200,text='<rss><channel><item><link>'+target+'news/1</link><title>Story</title><pubDate>Sat, 05 Dec 2026 18:00:00 GMT</pubDate></item></channel></rss>')
        if req.url.path=="/rss/feed/2/news":
            return httpx.Response(429,headers={"Retry-After":"120"})
        pytest.fail("Unexpected request after rate limit: "+str(req.url))
    report=await scan_approved_feeds(target,24,[],now=NOW,transport=httpx.MockTransport(handler),discover_directory=True)
    assert report.status=="feed_access_restricted"
    assert report.incomplete and report.coverage_status=="unverified"
    assert len(report.confirmed)==1 and report.confirmed[0].url==target+"news/1"
    assert calls==["/robots.txt","/","/rss","/rss/feed/1/news","/rss/feed/2/news"]
    assert report.metrics.http_requests==5
    assert report.authorized_source_roots==[]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed",[True,False])
async def test_reviewed_gazeta_feed_only_when_robots_permit(allowed):
    target="https://www.gazeta.ru/"
    endpoint=target+"export/rss/first.xml"
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\n"+("Allow: /" if allowed else "Disallow: /export/"))
        if req.url.path=="/":
            return httpx.Response(200,text="<html><body>News</body></html>")
        # Ordinary homepage discovery can probe the standard sitemap URL
        # to establish canonical origin when no sources are advertised.
        if req.url.path=="/sitemap.xml":
            return httpx.Response(404)
        if str(req.url)==endpoint and allowed:
            return httpx.Response(200,content=('<?xml version="1.0" encoding="windows-1251"?><rss><channel>'
                '<item><title>Новости</title><link>http://www.gazeta.ru/news/1.shtml</link>'
                '<pubDate>Sun, 06 Dec 2026 23:30:18 +0300</pubDate></item></channel></rss>').encode("cp1251"))
        pytest.fail("Unexpected request: "+str(req.url))
    report=await scan_approved_feeds(target,24,[],now=datetime(2026,12,6,20,35,tzinfo=timezone.utc),
        transport=httpx.MockTransport(handler),discover_directory=True)
    assert len(report.confirmed)==int(allowed)
    assert (endpoint in calls)==allowed
    assert report.incomplete and report.coverage_status=="unverified"
    if allowed:
        assert report.confirmed[0].published_at==datetime(2026,12,6,20,30,18,tzinfo=timezone.utc)
    else:
        assert any("No permitted" in warning for warning in report.errors)
