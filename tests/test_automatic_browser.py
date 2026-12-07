from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import json
import sqlite3
import sys

import httpx
import pytest
from fats_news.brain.store import BrainStore
from fats_news.brain.planner import ExecutionPlan
from fats_news.core.models import Article, DateStatus, DiscoveryReport, ScanMetrics, ScanMode
from fats_news.discovery.automatic_recovery import automatic_scan
from fats_news.discovery.browser_recovery import render_page, result
from fats_news.engine import EngineResult

ROOT = 'https://publisher.test/'
LIMITS = dict(max_requests=30, max_total_bytes=2**20, max_elapsed_seconds=30, max_source_documents=12)


def normal_report(now, *, status='extraction_failure', rows=(), requests=3):
    report = DiscoveryReport(ROOT, now, 24, status=status, incomplete=status!='complete',
        articles=list(rows), metrics=ScanMetrics(http_requests=requests, downloaded_bytes=100, parsed_documents=2))
    return EngineResult(report, ExecutionPlan(ScanMode.COLD))


def browser_out(now, status='browser_results', with_news=True):
    rows = [Article(ROOT+'news/123', 'Title', now-timedelta(minutes=2))] if with_news else []
    return result(ROOT,24,now,status,ScanMetrics(http_requests=4,downloaded_bytes=200,parsed_documents=3), rows)


@pytest.mark.asyncio
async def test_auto_fallback_budget_memory_and_warm(tmp_path):
    brain = BrainStore(tmp_path/'brain.sqlite3')
    calls=[]
    async def direct(budget,now):
        calls.append('direct')
        return normal_report(now)
    async def browser(target,hours,**kwargs):
        calls.append('browser')
        assert kwargs['verify_candidates']==8
        assert kwargs['max_requests']==(27 if len(calls)==2 else 30)
        return browser_out(kwargs['now'])
    kwargs=dict(renderer=browser,brain_factory=lambda:brain,available=True)
    got, info = await automatic_scan(ROOT.rstrip('/'),24,LIMITS,direct,**kwargs)
    assert calls==['direct','browser'] and got.report.mode==ScanMode.BROWSER
    assert got.plan.mode==ScanMode.BROWSER and len(got.report.confirmed)==1
    assert got.report.incomplete and got.report.coverage_status=='unverified'
    assert got.report.metrics.http_requests==7 and got.report.metrics.downloaded_bytes==300
    assert info['strategy_saved'] and got.brain_saved
    assert brain.stats()['browser_strategy_count']==1
    assert brain.get_browser_strategy(ROOT)=={'hours':24,'successes':1}
    got, info = await automatic_scan(ROOT,24,LIMITS,direct,**kwargs)
    assert calls==['direct','browser','browser'] and info['route']=='learned_browser_first'
    assert got.report.metrics.http_requests==4
    with sqlite3.connect(brain.db_path) as db:
        dump='\n'.join(db.iterdump())
    assert '/news/123' not in dump and 'Title' not in dump


@pytest.mark.asyncio
@pytest.mark.parametrize('status',['access_denied','access_challenge','robots_unavailable_or_restricted','rate_limited','resource_limit','feed_unavailable'])
async def test_restricted_never_render(status,tmp_path):
    async def direct(budget,now):return normal_report(now,status=status)
    async def browser(*args,**kw):pytest.fail('restricted publisher must not render')
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:BrainStore(tmp_path/'brain.sqlite3'))
    assert got.report.status==status and not info['attempted']


@pytest.mark.asyncio
async def test_confirmed_direct_no_browser(tmp_path,monkeypatch):
    async def direct(budget,now):return normal_report(now,status='complete',rows=[Article(ROOT+'news/1',published_at=now,date_status=DateStatus.CONFIRMED)])
    async def browser(*args,**kw):pytest.fail('direct success must not launch browser')
    monkeypatch.setattr('fats_news.discovery.automatic_recovery.webbrowser.open',lambda *a,**k:pytest.fail('unexpected GUI'))
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:BrainStore(tmp_path/'brain.sqlite3'))
    assert got.report.mode==ScanMode.COLD and info['status']=='not_needed'


@pytest.mark.asyncio
async def test_no_learn_and_missing_dependency(tmp_path):
    brain=BrainStore(tmp_path/'brain.sqlite3')
    async def direct(budget,now):return normal_report(now)
    async def browser(target,hours,**kw):return browser_out(kw['now'])
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,no_learn=True,brain_factory=lambda:brain)
    assert got.report.confirmed and not info['strategy_saved'] and brain.get_browser_strategy(ROOT) is None
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=False,brain_factory=lambda:brain)
    assert not info['attempted'] and info['status']=='browser_dependency_or_target_unavailable'


@pytest.mark.asyncio
async def test_shared_budget_exhaustion(tmp_path):
    async def direct(budget,now):return normal_report(now,requests=29)
    async def browser(*args,**kw):pytest.fail('budget exhausted')
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:BrainStore(tmp_path/'brain.sqlite3'))
    assert not info['attempted'] and info['status']=='browser_budget_exhausted'


@pytest.mark.asyncio
async def test_stale_route_falls_back_and_clears(tmp_path):
    brain=BrainStore(tmp_path/'brain.sqlite3');brain.save_browser_strategy(ROOT,24)
    calls=[]
    async def direct(budget,now):
        calls.append('direct');assert budget['max_requests']==26
        return normal_report(now)
    async def browser(target,hours,**kw):
        calls.append('browser');return browser_out(kw['now'],'browser_no_confirmed',False)
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:brain)
    assert calls==['browser','direct'] and not got.report.confirmed and brain.get_browser_strategy(ROOT) is None
    assert got.report.metrics.http_requests==7


@pytest.mark.asyncio
async def test_warm_policy_block_never_falls_back(tmp_path):
    brain=BrainStore(tmp_path/'brain.sqlite3');brain.save_browser_strategy(ROOT,24)
    async def direct(*args):pytest.fail('must stop after policy denial')
    async def browser(target,hours,**kw):return browser_out(kw['now'],'browser_policy_blocked',False)
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:brain)
    assert got.report.status=='browser_policy_blocked' and brain.get_browser_strategy(ROOT) is None


@pytest.mark.asyncio
async def test_periodic_normal_revalidation(tmp_path):
    brain=BrainStore(tmp_path/'brain.sqlite3')
    for _ in range(5):brain.save_browser_strategy(ROOT,24)
    async def direct(budget,now):return normal_report(now,status='complete',rows=[Article(ROOT+'news/1',published_at=now,date_status=DateStatus.CONFIRMED)])
    async def browser(*args,**kw):pytest.fail('normal route must be revalidated')
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,renderer=browser,available=True,brain_factory=lambda:brain)
    assert got.report.confirmed and brain.get_browser_strategy(ROOT) is None


@pytest.mark.asyncio
async def test_article_candidate_explicit_publication_verification():
    now=datetime(2026,12,5,21,tzinfo=timezone.utc)
    calls=[]
    async def renderer(*a,**kw):
        return b'<html><main><h2><a href="/news/abc123">Example story title</a></h2></main></html>',[],[],False
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nAllow: /\n')
        if req.url.path=='/news/abc123':return httpx.Response(200,headers={'content-type':'text/html'},text='<html><head><meta property="article:published_time" content="2026-12-05T20:00:00Z"/><title>Story</title></head><body><article>Text</article></body></html>')
        return httpx.Response(200,headers={'content-type':'text/html'},text='<html></html>')
    out=await render_page(ROOT,24,now=now,verify_candidates=8,max_requests=4,max_source_documents=3,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['counts']['CONFIRMED']==1,out
    assert calls==['/robots.txt','/','/news/abc123']
    assert out['articles'][0]['discovery_method']=='browser_article_verification'


@pytest.mark.asyncio
async def test_candidate_403_stops_and_never_confirms():
    calls=[]
    async def renderer(*a,**kw):return b'<main><a href="/news/abc123">News title one</a><a href="/news/def456">News title two</a></main>',[],[],False
    def handler(req):
        calls.append(req.url.path)
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nAllow: /\n')
        if req.url.path=='/':return httpx.Response(200,headers={'content-type':'text/html'},text='<html></html>')
        return httpx.Response(403,text='Forbidden')
    out=await render_page(ROOT,24,verify_candidates=8,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['status']=='browser_access_restricted' and not out['articles'] and len(calls)==3


def test_cli_default_and_no_browser(monkeypatch,tmp_path,capsys):
    import importlib; cli = importlib.import_module("fats_news.main")
    monkeypatch.setenv('FAST_NEWS_BRAIN_DB',str(tmp_path/'brain.sqlite3'))
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_JSON_FILE',str(tmp_path/'none.json'))
    monkeypatch.setenv('FAST_NEWS_PUBLISHER_FEEDS_FILE',str(tmp_path/'none2.json'))
    calls=[]
    class Engine:
        def __init__(self,**kw):pass
        async def scan(self,*a,**kw):calls.append('direct');return normal_report(kw.get('now') or datetime.now(timezone.utc))
    async def fake_auto(target,hours,limits,normal,**kw):
        calls.append('auto');return await normal(limits,datetime.now(timezone.utc)),{'attempted':True,'status':'browser_no_confirmed'}
    monkeypatch.setattr(cli,'NewsEngine',Engine)
    monkeypatch.setattr(cli,'automatic_scan',fake_auto)
    for flags in [[],['--no-browser'],['--direct-only'],['--cold'],['--audit']]:
        calls.clear();monkeypatch.setattr(sys,'argv',['fast-news',ROOT,'--json',*flags]);cli.main()
        payload=json.loads(capsys.readouterr().out)
        assert calls==(['auto','direct'] if not flags else ['direct'])
        assert ('browser' in payload)==(not flags)


def test_web_automatic_includes_browser_results(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('web_browser_adapter',Path(__file__).resolve().parents[1]/'fast-news-web/app.py')
    web=importlib.util.module_from_spec(spec);spec.loader.exec_module(web)
    def run(command,**kwargs):
        assert '--direct-only' not in command and '--open-on-failure' not in command
        payload={'report':{'articles':[{'url':ROOT+'news/123','title':'Example','date_status':'CONFIRMED','published_at':'2026-12-05T20:00:00Z','discovery_method':'browser_article_verification'}], 'mode':'BROWSER','status':'browser_results','incomplete':True,'coverage_status':'unverified','metrics':{},'errors':[]},'browser':{'attempted':True,'status':'browser_results'},'brain_saved':True}
        return SimpleNamespace(returncode=0,stdout=json.dumps(payload),stderr='')
    monkeypatch.setattr(web.subprocess,'run',run)
    out=web.scan(ROOT,24,'auto')
    assert len(out['articles'])==1 and out['mode']=='BROWSER'
    assert out['browser']['status']=='browser_results' and out['incomplete']
    assert 'Browser recovery: browser_results' in out['warnings']


def test_batch_retries_only_empty_without_gui(tmp_path,monkeypatch):
    from tools import validate_publishers as vp
    from pathlib import Path
    root='https://publisher.example.com/'
    queue=[root,'https://second.example.com/','https://third.example.com/']
    monkeypatch.setattr(vp,'load_queue',lambda path:queue)
    monkeypatch.setattr(vp.subprocess,'check_output',lambda *a,**k:'0'*40)
    catalog=tmp_path/'catalog.json';catalog.write_text('{}')
    journal=tmp_path/'journal.sqlite3'
    with vp.connect(journal) as db:
        failed=vp.failure_row(root,24,'extraction_failure',1)
        vp.record(db,failed)
        success=list(vp.failure_row(queue[1],24,'complete',1));success[5]=3;vp.record(db,success)
    calls=[]
    def run(command,**kwargs):
        assert root in command and '--open-on-failure' not in command and '--no-browser' not in command
        calls.append(command)
        report=asdict(normal_report(datetime.now(timezone.utc),rows=[Article(ROOT+'news/a',date_status=DateStatus.CONFIRMED)]))
        return SimpleNamespace(returncode=0,stdout=json.dumps(report,default=str),stderr='')
    monkeypatch.setattr(vp.subprocess,'run',run)
    assert vp.main(['--catalog',str(catalog),'--journal',str(journal),'--retry-empty','--confirm-authorized','--learn'])==0
    assert len(calls)==1
    with vp.connect(journal) as db:
        stats=vp.summary(db,queue,24)
    assert stats['attempted_publishers']==2 and stats['publishers_with_confirmed_urls']==2 and stats['publishers_remaining']==1


@pytest.mark.asyncio
async def test_manual_gui_only_explicit_flag(monkeypatch,tmp_path):
    opened=[]
    monkeypatch.setattr('fats_news.discovery.automatic_recovery.webbrowser.open',lambda url,new: opened.append(url) or True)
    async def direct(budget,now):return normal_report(now,status='access_denied')
    kwargs=dict(available=True,brain_factory=lambda:BrainStore(tmp_path/'brain.sqlite3'))
    await automatic_scan(ROOT,24,LIMITS,direct,**kwargs)
    assert not opened
    got,info=await automatic_scan(ROOT,24,LIMITS,direct,open_on_failure=True,**kwargs)
    assert opened==[ROOT] and info['manual_browser_requested'] and got.report.status=='access_denied'
