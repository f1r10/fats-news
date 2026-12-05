import json
from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.models import DateStatus
from fats_news.discovery.structured_lists import load_json_lists, parse_json_list, MAX_ROWS
from fats_news.discovery.alternative_sources import scan_approved_feeds

TARGET = 'https://www.publisher.test/'
API = TARGET + 'latest.json'
GOOD = TARGET + 'news/1'
NOW = datetime(2026, 12, 5, 18, 30, tzinfo=timezone.utc)
DESC = {'url': API, 'items_path': ['collection'], 'url_path': ['link'],
        'published_path': ['dates','firstPublished'], 'title_path': ['title']}

@pytest.fixture
def config(tmp_path, monkeypatch):
    p = tmp_path / 'sources.json'
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_JSON_FILE', str(p))
    def configure(rows):
        p.write_text(json.dumps({TARGET:rows}))
        return load_json_lists(TARGET)
    return configure


def record(url=GOOD, date='2026-12-05T18:00:00Z'):
    return {'link': url, 'dates': {'firstPublished':date}, 'title':'Headline'}


def test_mapping_nested_fields_scope_and_naive_dates(config):
    src = config([DESC])[0]
    body = {'collection':[record(),record('/news/2','2026-12-05T18:00:00'),
                          record('https://publisher.test.evil.test/a'), record('https://user@www.publisher.test/a'),
                          record('/news/3','2026-12-05'), {'link':'/news/4','dates':{'updated':'2026-12-05T18:00:00Z'}}]}
    result, capped = parse_json_list(json.dumps(body),src,API,'www.publisher.test')
    assert not capped and len(result)==4
    assert result[0].published_at == datetime(2026,12,5,18,tzinfo=timezone.utc)
    assert all(a.published_at is None for a in result[1:])
    assert result[0].metadata['publication_field']=='dates.firstPublished'

@pytest.mark.parametrize('unit,value',[('seconds',1796493600),('milliseconds',1796493600000)])
def test_explicit_numeric_unit(config,unit,value):
    src=config([{**DESC,'timestamp_unit':unit}])[0]
    a,_=parse_json_list(json.dumps({'collection':[record(date=value),record('/news/2',True)]}),src,API,'www.publisher.test')
    assert a[0].published_at == datetime.fromtimestamp(1796493600,tz=timezone.utc)
    assert a[1].published_at is None

@pytest.mark.parametrize('change',[{'published_path':['updated']},{'published_path':['last_mod']},
    {'published_path':['createdAt']},{'timestamp_unit':'guess'},{'items_path':'collection'},
    {'url':'http://www.publisher.test/latest.json'},{'url':'https://127.0.0.1/latest.json'},
    {'title_path':[]},{'arbitrary':True}])
def test_reject_unsafe_or_ambiguous_descriptor(config,change):
    with pytest.raises(ValueError):config([{**DESC,**change}])


def test_array_cap_and_schema_mismatch(config):
    src=config([DESC])[0]
    a,capped=parse_json_list(json.dumps({'collection':[record()]*(MAX_ROWS+1)}),src,API,'www.publisher.test')
    assert capped and len(a)==MAX_ROWS
    with pytest.raises(ValueError):parse_json_list('{}',src,API,'www.publisher.test')

@pytest.mark.asyncio
async def test_combined_sources_and_no_article_fetch(config):
    src=config([DESC]); feed=TARGET+'rss.xml'; calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nAllow: /\n')
        if req.url.path=='/rss.xml':return httpx.Response(200,text=f'<rss version="2.0"><channel><title>Test</title><link>{TARGET}</link><description>Test</description><item><title>A</title><link>{GOOD}</link><pubDate>Sat, 05 Dec 2026 18:00:00 GMT</pubDate></item></channel></rss>')
        if req.url.path=='/latest.json':return httpx.Response(200,json={'collection':[record(),record('/news/2'),record('/news/3','2026-12-05T18:05:00')]})
        pytest.fail('Unexpected request: '+str(req.url))
    r=await scan_approved_feeds(TARGET,24,[feed],json_lists=src,now=NOW,transport=httpx.MockTransport(handler))
    assert calls==['/robots.txt','/rss.xml','/latest.json']
    assert r.counts['CONFIRMED']==2 and r.counts['UNKNOWN_DATE']==1
    assert r.metrics.http_requests==3 and r.incomplete and r.coverage_status=='unverified'

@pytest.mark.asyncio
async def test_robots_denial_blocks_json(config):
    src=config([DESC]);calls=[]
    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(403)
    r=await scan_approved_feeds(TARGET,24,[],json_lists=src,now=NOW,transport=httpx.MockTransport(handler))
    assert calls==['/robots.txt'] and r.status=='feed_unavailable'

@pytest.mark.asyncio
async def test_conflicting_json_sources_remain_unknown(config):
    second=TARGET+'second.json';src=config([DESC,{**DESC,'url':second}])
    def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(404)
        return httpx.Response(200,json={'collection':[record(date='2026-12-05T18:05:00Z' if req.url.path=='/second.json' else '2026-12-05T18:00:00Z')]})
    r=await scan_approved_feeds(TARGET,24,[],json_lists=src,now=NOW,transport=httpx.MockTransport(handler))
    assert not r.confirmed and r.articles[0].date_status==DateStatus.UNKNOWN_DATE

@pytest.mark.parametrize('flags,use_json',[([],True),(['--direct-only'],False),(['--cold'],False),(['--audit'],False)])
def test_cli_automatic_json_route(config,monkeypatch,capsys,tmp_path,flags,use_json):
    import importlib,sys
    from fats_news.engine import EngineResult
    from fats_news.brain.planner import ExecutionPlan
    from fats_news.core.models import DiscoveryReport,ScanMode
    cli=importlib.import_module('fats_news.main');src=config([DESC]);calls=[]
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE',str(tmp_path/'absent.json'))
    async def feeds(target,hours,endpoints,**kwargs):
        assert endpoints==[] and kwargs['json_lists']==src
        calls.append('json');return DiscoveryReport(target,NOW,hours,mode=ScanMode.FEEDS,incomplete=True)
    class Engine:
        def __init__(self,**kwargs):pass
        async def scan(self,target,hours,**kwargs):
            calls.append('direct');return EngineResult(DiscoveryReport(target,NOW,hours),ExecutionPlan(ScanMode.COLD))
    monkeypatch.setattr(cli,'scan_approved_feeds',feeds);monkeypatch.setattr(cli,'NewsEngine',Engine)
    monkeypatch.setattr(sys,'argv',['fast-news',TARGET,'--json',*flags]);cli.main()
    r=json.loads(capsys.readouterr().out)
    assert calls==(['json'] if use_json else ['direct']) and not r['brain_saved']


def test_malformed_links_do_not_abort_valid_results(config):
    src=config([DESC])[0]
    body={'collection':[record('https://['),record('https://www.publisher.test/news/with space'),
                        record('https://www.publisher.test/news/\nabc'),record(GOOD)]}
    a,_=parse_json_list(json.dumps(body),src,API,'www.publisher.test')
    assert [x.url for x in a]==[GOOD]

@pytest.mark.asyncio
async def test_http_denial_stops_other_json_requests(config):
    src=config([DESC,{**DESC,'url':TARGET+'second.json'}]);calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt':return httpx.Response(404)
        return httpx.Response(403)
    r=await scan_approved_feeds(TARGET,24,[],json_lists=src,now=NOW,transport=httpx.MockTransport(handler))
    assert calls==['/robots.txt','/latest.json'] and r.status=='feed_unavailable'

@pytest.mark.asyncio
async def test_combined_source_cap(config):
    src=config([{**DESC,'url':TARGET+f'api{i}.json'} for i in range(32)])
    with pytest.raises(ValueError):
        await scan_approved_feeds(TARGET,24,[TARGET+'rss.xml'],json_lists=src,now=NOW)


def test_configured_json_timezone_is_explicit(config):
    src = config([{**DESC, 'publication_timezone':'Asia/Shanghai'}])[0]
    a,_ = parse_json_list(json.dumps({'collection':[record(date='2026-12-06 03:00:00'),record('/news/2','2026-12-05'),record('/news/3','2026-12-05T18:00:00Z')]}),src,API,'www.publisher.test')
    assert a[0].published_at == datetime(2026,12,5,19,tzinfo=timezone.utc)
    assert a[1].published_at is None
    assert a[2].published_at == datetime(2026,12,5,18,tzinfo=timezone.utc)


@pytest.mark.parametrize('change',[{'publication_timezone':'Invalid/Zone'},{'publication_timezone':42},{'publication_timezone':'Asia/Shanghai','timestamp_unit':'milliseconds'}])
def test_invalid_configured_json_timezone(config,change):
    with pytest.raises(ValueError):
        config([{**DESC,**change}])


def test_json_timezone_ambiguous_dst_remains_unknown(config):
    src = config([{**DESC,'publication_timezone':'Europe/Amsterdam'}])[0]
    a,_ = parse_json_list(json.dumps({'collection':[record(date='2026-10-25T02:30:00'),record('/news/2','2026-03-29T02:30:00')]}),src,API,'www.publisher.test')
    assert all(x.published_at is None for x in a)
