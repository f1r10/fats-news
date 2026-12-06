import json
from datetime import datetime,timezone
import httpx
import pytest
from fats_news.brain.site_learning import train_site,lookup_plan,replay,unavailable_result,learning_path

ROOT="https://publisher.example.com/"
NOW=datetime(2026,12,6,17,tzinfo=timezone.utc)
FEED=ROOT+"rss.xml"

def feed():
    rows=[("recent","Sun, 06 Dec 2026 16:30:00 GMT"),
          ("day","Sun, 06 Dec 2026 10:00:00 GMT"),
          ("older","Fri, 04 Dec 2026 12:00:00 GMT"),
          ("boundary","Tue, 01 Dec 2026 12:00:00 GMT")]
    return "<rss><channel>"+"".join(f"<item><title>{name}</title><link>{ROOT}news/{name}</link><pubDate>{dt}</pubDate></item>" for name,dt in rows)+"</channel></rss>"

@pytest.mark.asyncio
async def test_learning_then_fixed_replay_multiple_windows(tmp_path,monkeypatch):
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head><body>News</body></html>')
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        return httpx.Response(404)
    path=tmp_path/"study.sqlite3"
    transport=httpx.MockTransport(handler)
    evidence=await train_site(ROOT,(1,24,72),path=path,now=NOW,accept_provisional=True,transport=transport)
    assert all(w["activated"] for w in evidence["windows"]),evidence
    for h,count in [(1,1),(24,2),(72,3)]:
        calls.clear()
        plan,study=lookup_plan(ROOT,h,path)
        assert plan and study
        result,_,reason,horizon=await replay(plan[0],h,NOW,transport=transport)
        assert reason is None and horizon and len(result.report.confirmed)==count
        assert calls==[ROOT+"robots.txt",FEED]
        assert result.report.incomplete and result.report.coverage_status=="unverified"
    plan,study=lookup_plan(ROOT,96,path)
    assert plan is None and study
    assert unavailable_result(ROOT,96,study,NOW).report.status=="site_learning_required"
    import sqlite3
    with sqlite3.connect(path) as db:
        dump="\n".join(db.iterdump())
    assert ROOT+"news/recent" not in dump
    assert ROOT+"news/day" not in dump

@pytest.mark.asyncio
async def test_policy_change_never_replays_source(tmp_path,monkeypatch):
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    path=tmp_path/"study.sqlite3"
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>')
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        return httpx.Response(404)
    await train_site(ROOT,(24,),path=path,now=NOW,accept_provisional=True,transport=httpx.MockTransport(handler))
    plan,_=lookup_plan(ROOT,24,path)
    def denied(req):
        assert req.url.path=="/robots.txt"
        return httpx.Response(200,text="User-agent: *\nDisallow: /")
    result,_,reason,_=await replay(plan[0],24,NOW,transport=httpx.MockTransport(denied))
    assert reason=="learned_source_policy_changed"
    assert result.report.metrics.http_requests==1
    assert not result.report.confirmed

@pytest.mark.asyncio
async def test_empty_learning_does_not_activate(tmp_path,monkeypatch):
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    def denied(req):
        assert req.url.path=="/robots.txt"
        return httpx.Response(200,text="User-agent: *\nDisallow: /")
    path=tmp_path/"study.sqlite3"
    evidence=await train_site(ROOT,(1,24,72),path=path,now=NOW,transport=httpx.MockTransport(denied))
    assert evidence["restricted"]
    plan,study=lookup_plan(ROOT,24,path)
    assert plan is None and study
    assert evidence["reference_metrics"]["http_requests"]==1

def test_missing_database_does_not_create_file(tmp_path):
    p=tmp_path/"absent.sqlite3"
    assert lookup_plan(ROOT,24,p)==(None,None)
    assert not p.exists()


@pytest.mark.asyncio
async def test_training_crawl_delay_does_not_send_unaffordable_request(tmp_path,monkeypatch):
    from fats_news.brain.site_learning import TRAIN_LIMITS
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        assert req.url.path=="/robots.txt"
        return httpx.Response(200,text="User-agent: *\nAllow: /\nCrawl-delay: 60")
    limits=dict(TRAIN_LIMITS,max_elapsed_seconds=1)
    result=await train_site(ROOT,(24,),path=tmp_path/"study.sqlite3",now=NOW,
        accept_provisional=True,train_limits=limits,transport=httpx.MockTransport(handler))
    assert calls==[ROOT+"robots.txt"]
    assert not result["windows"][0]["activated"]


def test_learning_database_is_not_ordinary_brain(tmp_path,monkeypatch):
    p=tmp_path/"brain.sqlite3"
    monkeypatch.setenv("FAST_NEWS_BRAIN_DB",str(p))
    monkeypatch.setenv("FAST_NEWS_SITE_LEARN_DB",str(p))
    with pytest.raises(ValueError):
        learning_path()


@pytest.mark.asyncio
async def test_structured_first_does_not_expand_83_ordinary_archives(tmp_path,monkeypatch):
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    calls=[]
    news=ROOT+"googlenews.xml"
    index=ROOT+"sitemap.xml"
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text=f"User-agent: *\nAllow: /\nSitemap: {index}\nSitemap: {news}")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head><body><a href="/home/page/105316">Page</a></body></html>')
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        if str(req.url)==news:
            return httpx.Response(200,text='<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url><loc>'+ROOT+'news/recent</loc><news:news><news:title>recent</news:title><news:publication_date>2026-12-06T16:30:00Z</news:publication_date></news:news></url></urlset>')
        if str(req.url)==index:
            return httpx.Response(200,text='<sitemapindex>'+''.join(f'<sitemap><loc>{index}?page={i}</loc></sitemap>' for i in range(1,84))+'</sitemapindex>')
        if req.url.path=="/sitemap.xml":
            return httpx.Response(200,text='<urlset><url><loc>'+ROOT+'archive/story</loc></url></urlset>')
        return httpx.Response(404)
    path=tmp_path/"study.sqlite3"
    transport=httpx.MockTransport(handler)
    evidence=await train_site(ROOT,(1,24,72),path=path,now=NOW,accept_provisional=True,transport=transport)
    assert all(w["activated"] for w in evidence["windows"]),json.dumps(evidence,indent=2)
    assert sum("?page=" in u for u in calls)<12
    assert not any("/home/page/" in u for u in calls)
    assert all(w["replay_metrics"]["http_requests"]==2 for w in evidence["windows"])
    assert all(w["primary_sources"]==[FEED] for w in evidence["windows"])
    assert evidence["reference_incomplete"]

def test_numbered_html_cursor_is_not_stable():
    from fats_news.brain.site_learning import stable_root
    assert not stable_root(ROOT+"home/page/105316")
    assert stable_root(FEED)
