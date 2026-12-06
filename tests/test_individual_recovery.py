from datetime import datetime,timezone
import json
import httpx
import pytest
from fats_news.core.models import Article
from fats_news.discovery.individual import (
    ROUTES, article_link, header_clocks, local_clock, evaluate, scan_individual,
    scan_special, XINHUA, XINHUA_URL, SKY, SKY_FEEDS,
)

NOW=datetime(2026,12,6,17,tzinfo=timezone.utc)

def test_individual_observed_paths_only():
    r=ROUTES['masrawy.com']
    url=r.root+'news/news_regions/details/2026/12/6/123/a-story'
    assert article_link(url,r.root,r)==url
    assert article_link('/currency',r.root,r) is None
    assert article_link(url.replace('www.masrawy.com','other.example'),r.root,r) is None

@pytest.mark.parametrize('host,path,label,expected',[
    ('masrawy.com','news/news_regions/details/2026/12/6/123/story','04:22 م 06/12/2026',datetime(2026,12,6,16,22)),
    ('alanbatnews.net','article/123','تاريخ النشر : السبت - pm 03:01 | 2026-12-05',datetime(2026,12,5,15,1)),
    ('alwakaai.com','article/123','تاريخ النشر : الأحد - 6-12-2026 - 7:04 PM',datetime(2026,12,6,19,4)),
    ('gunaz.tv','az/post/123','2026.12.06, 13:15',datetime(2026,12,6,13,15)),
])
def test_reviewed_header_formats(host,path,label,expected):
    url=ROUTES[host].root+path
    body=('<html><head><meta charset="utf-8"></head><body><h1>Headline</h1>'
          '<div class="updated">05:00 م 06/12/2026</div><div>'+label+'</div>'
          '<h2>Other article</h2><p>07:00 م 06/12/2026</p></body></html>').encode()
    assert header_clocks(body,url,host,'Headline')==[expected]

def test_timezone_hypothesis_never_becomes_confirmed():
    articles=[Article('https://gunaz.tv/az/post/123')]
    clocks={articles[0].url:[datetime(2026,12,6,13,15)]}
    rows,h=evaluate(articles,clocks,('Asia/Baku','Asia/Tehran'),NOW,24)
    assert rows[0].published_at is None and rows[0].date_status.value=='UNKNOWN_DATE'
    assert h['Asia/Baku']['hypothetical_recent_count']==1
    assert not h['Asia/Baku']['corroborated']

def test_timezone_calibration_requires_distinct_explicit_anchors():
    articles=[Article(f'https://alwakaai.com/article/{i}',published_at=datetime(2026,12,6,12,i,tzinfo=timezone.utc)) for i in range(3)]
    clocks={a.url:[datetime(2026,12,6,15,i)] for i,a in enumerate(articles)}
    _,h=evaluate(articles,clocks,('Asia/Amman','Asia/Baku'),NOW,24)
    assert h['Asia/Amman']['corroborated']
    assert h['Asia/Baku']['contradictions']==3

@pytest.mark.asyncio
async def test_individual_route_does_not_expand_archives():
    root=ROUTES['masrawy.com'].root
    path='news/news_regions/details/2026/12/6/123/story'
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=='/robots.txt':
            return httpx.Response(200,text='User-agent: *\nAllow: /')
        if req.url.path in ('/Today','/channel/news'):
            return httpx.Response(200,text=f'<html><body><a href="/{path}">Actual headline</a><a href="/currency">Money</a></body></html>')
        assert req.url.path=='/'+path
        return httpx.Response(200,text='<html><head><meta charset="utf-8"><meta property="og:type" content="article"></head>'
            '<h1>Actual headline</h1><p>04:22 م 06/12/2026</p></html>')
    result=await scan_individual('masrawy.com',now=NOW,transport=httpx.MockTransport(handler))
    assert len(calls)==4
    assert result['counts']=={'UNKNOWN_DATE':1}
    assert result['timezone_hypotheses']['Africa/Cairo']['hypothetical_recent_count']==1
    assert result['confirmed']==[]

@pytest.mark.asyncio
async def test_individual_respects_robots():
    def handler(req):
        assert req.url.path=='/robots.txt'
        return httpx.Response(200,text='User-agent: *\nDisallow: /')
    result=await scan_individual('alwakaai.com',now=NOW,transport=httpx.MockTransport(handler))
    assert result['metrics']['http_requests']==1
    assert result['confirmed']==[]

@pytest.mark.asyncio
async def test_xinhua_exact_json_conditional_not_confirmed():
    def handler(req):
        if req.url.path=='/robots.txt':
            return httpx.Response(200,text='User-agent: *\nAllow: /')
        assert str(req.url)==XINHUA_URL
        return httpx.Response(200,json={'datasource':[{'publishUrl':'https://english.news.cn/20261206/story.html',
            'publishTime':'2026-12-06 22:00:00','title':'Article'}]})
    result=await scan_special(XINHUA,now=NOW,transport=httpx.MockTransport(handler))
    assert result['metrics']['http_requests']==2
    assert result['hypothetical_recent_count']==1
    assert result['counts']['CONFIRMED']==0

@pytest.mark.asyncio
async def test_sky_feeds_only_never_fetch_publisher():
    def handler(req):
        assert req.url.host=='feeds.skynews.com'
        if req.url.path=='/robots.txt':
            return httpx.Response(200,text='User-agent: *\nAllow: /')
        assert str(req.url) in SKY_FEEDS
        return httpx.Response(200,text='<rss><channel><item><title>News</title>'
            '<link>https://news.sky.com/story/article-123</link>'
            '<pubDate>Sun, 06 Dec 2026 15:00:00 GMT</pubDate></item></channel></rss>')
    result=await scan_special(SKY,now=NOW,transport=httpx.MockTransport(handler))
    assert result['counts']['CONFIRMED']==1
    assert result['metrics']['http_requests']==8


@pytest.mark.asyncio
async def test_existing_timezone_does_not_create_self_corroboration(monkeypatch):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES',json.dumps({'www.masrawy.com':'Africa/Cairo'}))
    root=ROUTES['masrawy.com'].root
    path='news/news_regions/details/2026/12/6/123/story'
    def handler(req):
        if req.url.path=='/robots.txt':
            return httpx.Response(200,text='User-agent: *\\nAllow: /'.replace('\\n','\n'))
        if req.url.path in ('/Today','/channel/news'):
            return httpx.Response(200,text=f'<a href="/{path}">Headline</a>')
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:22:00"></head><h1>Headline</h1></html>')
    result=await scan_individual('masrawy.com',now=NOW,transport=httpx.MockTransport(handler))
    assert result['counts']=={'UNKNOWN_DATE':1}
    assert result['timezone_hypotheses']['Africa/Cairo']['same_article_matches']==0
    assert result['timezone_hypotheses']['Africa/Cairo']['hypothetical_recent_count']==1
