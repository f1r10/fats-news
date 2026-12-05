from datetime import datetime, timezone
import json
from types import SimpleNamespace

import httpx
import pytest

from tools.recover_publishers import STRATEGIES, activate, can_activate, descriptors, load_descriptors, install_hints
from fats_news.discovery.alternative_sources import scan_approved_feeds

NOW=datetime(2026,12,5,20,0,tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_xinhua_specific_mapping_and_timezone(tmp_path,monkeypatch):
    profile=STRATEGIES['english.news.cn']; rows=descriptors(profile,True)
    sources=load_descriptors(profile['target'],rows); calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt': return httpx.Response(200,text='User-agent: *\nAllow: /\n')
        return httpx.Response(200,json={'datasource':[{'publishUrl':'/20261206/a/c.html','publishTime':'2026-12-06 03:00:00','title':'Example'}, {'publishUrl':'https://www.news.cn/20261206/a/c.html','publishTime':'2026-12-06 03:00:00'}]})
    report=await scan_approved_feeds(profile['target'],24,[],json_lists=sources,now=NOW,transport=httpx.MockTransport(handler))
    assert len(report.confirmed)==1 and report.confirmed[0].published_at.hour==19
    assert len(calls)==2
    path=tmp_path/'json.json';monkeypatch.setenv('FAST_NEWS_PUBLISHER_JSON_FILE',str(path))
    assert activate(profile,rows,report)
    assert json.loads(path.read_text())[profile['target']][0]['publication_timezone']=='Asia/Shanghai'
    assert not descriptors(profile,False)[0].get('publication_timezone')

@pytest.mark.asyncio
async def test_failed_robots_never_saved(tmp_path,monkeypatch):
    profile=STRATEGIES['apa.az'];calls=[]
    def handler(req):
        calls.append(req.url.path);return httpx.Response(403)
    report=await scan_approved_feeds(profile['target'],24,profile['feeds'],now=NOW,transport=httpx.MockTransport(handler))
    path=tmp_path/'feeds.json';monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE',str(path))
    assert calls==['/robots.txt'] and not activate(profile,[],report) and not path.exists()


def test_partial_snapshot_not_saved():
    r=SimpleNamespace(status='feed_results',confirmed=[object()],counts={'UNKNOWN_DATE':0},executed_sources=['a'])
    assert not can_activate(r,['a','b'])
    r.counts['UNKNOWN_DATE']=1
    assert not can_activate(r,['a'])


def test_catalog_hints_keep_original_inventory(tmp_path,monkeypatch):
    p=tmp_path/'catalog.json'; original={'schema_version':1,'coverage':'unverified','queue':['https://apa.az/'],'sites':{'https://apa.az/':{'sources':['https://apa.az/example.xml'],'provenance':['previous']}}}
    p.write_text(json.dumps(original));monkeypatch.setenv('FAST_NEWS_PUBLISHER_CATALOG',str(p))
    install_hints(STRATEGIES['apa.az']); out=json.loads(p.read_text())
    assert out['queue']==original['queue'] and 'https://apa.az/example.xml' in out['sites']['https://apa.az/']['sources']
    assert 'https://apa.az/sitemap_az.xml' in out['sites']['https://apa.az/']['sources']


def test_distinct_editions_and_reuters_restricted():
    assert not STRATEGIES['reuters.com']['feeds']
    assert STRATEGIES['apa.az']['target']!=STRATEGIES['en.apa.az']['target']
    assert STRATEGIES['news.cn']['target']!=STRATEGIES['english.news.cn']['target']
    assert STRATEGIES['elpais.com']['target']!=STRATEGIES['english.elpais.com']['target']
