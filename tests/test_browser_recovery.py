import json
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fats_news.core.client import HTTPResponse
from fats_news.core.models import Article, ScanMetrics
from fats_news.discovery.homepage import AccessPolicy
from urllib.robotparser import RobotFileParser
from tools.browser_recovery import (may_render, permitted_resource, blocked_response,
    response_headers, render_page, result, target_url)

ROOT = 'https://publisher.test/'

@pytest.mark.parametrize('status', ['access_denied','access_challenge','rate_limited',
    'robots_unavailable_or_restricted','resource_limit','server_unavailable','unrecognized'])
def test_terminal_status_never_renders(status):
    assert not may_render({'status':status, 'articles':[]})

@pytest.mark.parametrize('warning', ['Homepage blocked by robots.txt', 'HTTP 403', 'HTTP 429', 'AccessChallenge: test'])
def test_denial_warning_never_renders(warning):
    assert not may_render({'status':'extraction_failure','errors':[warning]})


def test_only_when_no_confirmed_news():
    assert may_render({'status':'extraction_failure','articles':[]})
    assert not may_render({'status':'extraction_failure','articles':[{'date_status':'CONFIRMED'}]})

@pytest.mark.parametrize('url', ['http://publisher.test/','https://user:pw@publisher.test/', 'https://127.0.0.1/','https://publisher.test:8443/'])
def test_invalid_target(url):
    with pytest.raises(ValueError):
        target_url(url)


def test_resource_scope():
    robots = RobotFileParser(); robots.parse(['User-agent: *','Disallow: /private/'])
    policy = AccessPolicy(ROOT, robots=robots, allowed=True)
    assert permitted_resource(policy, ROOT+'app.js','GET','script')
    assert not permitted_resource(policy, ROOT+'private/x.json','GET','xhr')
    assert not permitted_resource(policy, 'https://other.test/x','GET','script')
    assert not permitted_resource(policy, ROOT+'api','POST','xhr')
    assert not permitted_resource(policy, ROOT+'news','GET','document')


def test_restrictions_and_headers():
    r = HTTPResponse(ROOT,403,httpx.Headers({'Set-Cookie':'secret','content-encoding':'gzip','content-type':'text/html'}),b'blocked')
    assert blocked_response(r)
    assert response_headers(r)=={'content-type':'text/html'}
    r.status_code=200; r.content=b'<title>Just a moment...</title>'
    assert blocked_response(r)


def test_date_validation_and_dedup():
    now = datetime.now(timezone.utc)
    a = Article(ROOT+'news/a',published_at=now-timedelta(hours=1))
    b = Article(ROOT+'news/b')
    c = Article('https://other.test/news/c',published_at=now)
    out = result(ROOT,24,now,'browser_results',ScanMetrics(),[a,a,b,c],[a.url,a.url,c.url])
    assert out['counts']=={'CONFIRMED':1,'UNKNOWN_DATE':1,'OUT_OF_RANGE':0,'FUTURE_DATE':0}
    assert out['unverified_links']==[]
    assert out['incomplete'] and not out['brain_saved']

@pytest.mark.asyncio
async def test_robots_restriction_prevents_browser_launch():
    called=[]
    async def renderer(*args,**kwargs):
        pytest.fail('must not launch browser')
    def handler(req):
        called.append(req.url.path)
        return httpx.Response(200,text='User-agent: *\nDisallow: /\n')
    out=await render_page(ROOT,24,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['status']=='browser_policy_blocked'
    assert called==['/robots.txt']

@pytest.mark.asyncio
async def test_403_prevents_browser_launch():
    async def renderer(*args,**kwargs):
        pytest.fail('must not launch browser')
    def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nDisallow: /private/\n')
        return httpx.Response(403,text='Forbidden')
    out=await render_page(ROOT,24,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['status']=='browser_access_restricted'
    assert out['metrics']['http_requests']==2

@pytest.mark.asyncio
async def test_browser_structured_result_with_real_parser():
    now=datetime.now(timezone.utc)-timedelta(minutes=5)
    rows=[{'url':ROOT+f'news/{i}','publishedAt':int(now.timestamp()*1000),'title':f'News {i}'} for i in range(3)]
    async def renderer(*args,**kwargs):
        return b'<html><body></body></html>', [(ROOT+'latest.json',json.dumps(rows).encode())], [], False
    def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nDisallow: /private/\n')
        return httpx.Response(200,headers={'content-type':'text/html'},text='<html></html>')
    out=await render_page(ROOT,24,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['status']=='browser_results',out
    assert out['counts']['CONFIRMED']==3

@pytest.mark.asyncio
async def test_stopped_browser_discards_observed_payloads():
    async def renderer(*args,**kwargs):
        return b'',[(ROOT+'latest.json',b'{}')],['Access restriction'],True
    def handler(req):
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nDisallow: /private/\n')
        return httpx.Response(200,headers={'content-type':'text/html'},text='<html></html>')
    out=await render_page(ROOT,24,transport=httpx.MockTransport(handler),renderer=renderer)
    assert out['status']=='browser_access_restricted' and not out['articles']

@pytest.mark.asyncio
async def test_wrapper_opens_user_browser_only_when_requested(monkeypatch, capsys):
    from tools import browser_recovery as mod
    opened=[]
    async def direct(*args):
        return {'report':{'target_url':ROOT,'status':'access_denied','articles':[]}}
    async def render(*args,**kw):
        pytest.fail('must not render after access_denied')
    monkeypatch.setattr(mod,'normal_scan',direct)
    monkeypatch.setattr(mod,'render_page',render)
    monkeypatch.setattr(mod.webbrowser,'open',lambda u,new:opened.append(u) or True)
    args=SimpleNamespace(url=ROOT,hours=24,open_only=False,render_only=False,
        confirm_authorized=True,headed=False,open_on_failure=False,json=True,limit=5)
    await mod.run(args)
    assert opened==[]
    assert json.loads(capsys.readouterr().out)['browser'] is None
    args.open_on_failure=True
    await mod.run(args)
    assert opened==[ROOT]
    assert json.loads(capsys.readouterr().out)['manual_browser_requested'] is True

@pytest.mark.asyncio
async def test_wrapper_uses_renderer_after_eligible_empty_scan(monkeypatch, capsys):
    from tools import browser_recovery as mod
    async def direct(*args):
        return {'report':{'target_url':ROOT,'status':'extraction_failure','articles':[]}}
    async def render(*args,**kw):
        return {'counts':{'CONFIRMED':3},'status':'browser_results'}
    monkeypatch.setattr(mod,'normal_scan',direct)
    monkeypatch.setattr(mod,'render_page',render)
    monkeypatch.setattr(mod.webbrowser,'open',lambda *a,**kw:pytest.fail('must not open if confirmed results exist'))
    args=SimpleNamespace(url=ROOT,hours=24,open_only=False,render_only=False,
        confirm_authorized=True,headed=False,open_on_failure=True,json=True,limit=5)
    await mod.run(args)
    assert json.loads(capsys.readouterr().out)['browser']['counts']['CONFIRMED']==3
