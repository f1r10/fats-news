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


@pytest.mark.asyncio
async def test_failed_primary_switches_to_observed_alternate(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.core.models import SourceKind, ScanMetrics, Article
    from fats_news.discovery.sources import SourceDiscovery, SourceObservation
    from fats_news.brain.models import SiteProfile, SourcePlan, PlanRole
    from dataclasses import replace
    backup=ROOT+"backup.rss"
    rows=[Article(ROOT+"news/recent",published_at=datetime(2026,12,6,16,30,tzinfo=timezone.utc)),
          Article(ROOT+"news/old",published_at=datetime(2026,12,1,12,tzinfo=timezone.utc))]
    observations=[SourceObservation(url=u,success=True,kind=SourceKind.RSS,parser_id="rss",
                     parser_version=1,articles_found=2,dated_articles=2,recent_articles=1,duration_ms=ms)
                  for u,ms in [(FEED,1),(backup,50)]]
    ref=SourceDiscovery(articles=rows,observations=observations,source_articles={FEED:rows,backup:rows})
    async def explore(*args,**kwargs):
        return ref,ScanMetrics(),ROOT,None,None,False
    monkeypatch.setattr(sl,"explore",explore)
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss",role=PlanRole.PRIMARY,observed_window_hours=125,date_quality=1),
        SourcePlan(backup,SourceKind.RSS,"rss",role=PlanRole.FALLBACK,observed_window_hours=125,date_quality=1)))
    monkeypatch.setattr(sl,"choose_profile",lambda *a:profile)
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if str(req.url)==FEED:
            return httpx.Response(404)
        assert str(req.url)==backup
        return httpx.Response(200,text="<rss><channel><item><title>recent</title><link>"+ROOT+"news/recent</link><pubDate>Sun, 06 Dec 2026 16:30:00 GMT</pubDate></item><item><title>old</title><link>"+ROOT+"news/old</link><pubDate>Tue, 01 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>")
    db=tmp_path/"study.sqlite3"
    evidence=await train_site(ROOT,(24,),path=db,now=NOW,accept_provisional=True,transport=httpx.MockTransport(handler))
    assert evidence["windows"][0]["activated"],json.dumps(evidence,indent=2)
    assert evidence["windows"][0]["primary_sources"]==[backup]
    assert len(evidence["windows"][0]["attempts"])==2
    assert calls.count(FEED)==1 and calls.count(backup)==1
    plan,_=lookup_plan(ROOT,24,db)
    assert [s.url for s in plan[0].primary_sources]==[backup]


@pytest.mark.asyncio
async def test_refresh_reuses_healthy_nonpaginated_feed_without_discovery(tmp_path,monkeypatch):
    from fats_news.brain.site_learning import refresh_site
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>')
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        return httpx.Response(404)
    db=tmp_path/"study.sqlite3"
    transport=httpx.MockTransport(handler)
    trained=await train_site(ROOT,(1,24,72),path=db,now=NOW,accept_provisional=True,transport=transport)
    assert all(w["activated"] for w in trained["windows"])
    calls.clear()
    result=await refresh_site(ROOT,(1,24,72),path=db,now=NOW,transport=transport)
    assert calls==[ROOT+"robots.txt",FEED]
    assert [w["confirmed"] for w in result["windows"]]==[1,2,3]
    assert all(w["healthy"] for w in result["windows"])
    assert result["http_requests"]==2
    _,stored=lookup_plan(ROOT,24,db)
    assert stored==trained


@pytest.mark.asyncio
async def test_refresh_missing_plan_issues_no_requests(tmp_path):
    from fats_news.brain.site_learning import refresh_site
    def handler(req):
        raise AssertionError("Refresh must not discover unknown publishers")
    result=await refresh_site(ROOT,(1,24,72),path=tmp_path/"absent.sqlite3",now=NOW,
                              transport=httpx.MockTransport(handler))
    assert result["http_requests"]==0
    assert all(w["status"]=="site_learning_required" for w in result["windows"])


@pytest.mark.asyncio
async def test_partial_learning_returns_current_results_without_false_activation(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.core.models import Article
    from fats_news.discovery.sources import SourceDiscovery, SourceObservation
    from fats_news.brain.models import SiteProfile, SourcePlan, PlanRole
    from fats_news.core.models import SourceKind, ScanMetrics
    rows=[Article(ROOT+"news/recent",published_at=datetime(2026,12,6,16,30,tzinfo=timezone.utc)),
          Article(ROOT+"news/missing",published_at=datetime(2026,12,6,15,30,tzinfo=timezone.utc)),
          Article(ROOT+"news/day",published_at=datetime(2026,12,6,10,tzinfo=timezone.utc)),
          Article(ROOT+"news/older",published_at=datetime(2026,12,4,12,tzinfo=timezone.utc)),
          Article(ROOT+"news/boundary",published_at=datetime(2026,12,1,12,tzinfo=timezone.utc))]
    obs=SourceObservation(url=FEED,success=True,kind=SourceKind.RSS,parser_id="rss",parser_version=1,
                          articles_found=5,dated_articles=5,recent_articles=3)
    ref=SourceDiscovery(articles=rows,observations=[obs],source_articles={FEED:rows},truncated=True)
    async def explore(*a,**kw):
        return ref,ScanMetrics(),ROOT,None,None,False
    monkeypatch.setattr(sl,"explore",explore)
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss",role=PlanRole.PRIMARY,observed_window_hours=125,date_quality=1),))
    monkeypatch.setattr(sl,"choose_profile",lambda *a:profile)
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        assert str(req.url)==FEED
        return httpx.Response(200,text=feed())
    transport=httpx.MockTransport(handler)
    db=tmp_path/"partial.sqlite3"
    evidence=await sl.train_site(ROOT,(24,),path=db,now=NOW,accept_provisional=True,transport=transport)
    assert not evidence["windows"][0]["activated"]
    assert evidence["windows"][0]["partial_saved"],json.dumps(evidence)
    assert sl.lookup_plan(ROOT,24,db)[0] is None
    plan,proof=sl.lookup_partial_plan(ROOT,24,db)
    assert proof["status"]=="partial_saved"
    result,_,_,_=await sl.replay(plan,24,NOW,transport=transport)
    sl.mark_partial(result)
    assert result.report.status=="learned_partial_results"
    assert result.report.incomplete and result.report.coverage_status=="unverified"
    assert len(result.report.confirmed)==2
    refreshed=await sl.refresh_site(ROOT,(24,),path=db,now=NOW,transport=transport)
    assert refreshed["windows"][0]["confirmed"]==2
    assert not refreshed["windows"][0]["healthy"]
    # A later strict training must not revive the partial route.
    await sl.train_site(ROOT,(24,),path=db,now=NOW,accept_provisional=False,transport=transport)
    assert sl.lookup_partial_plan(ROOT,24,db) is None


def test_aawsat_reviewed_identity_only_observed_urls_and_conflicts():
    from fats_news.discovery.article_identity import article_identity,merge_identity,normalize_discovery
    from fats_news.discovery.sources import SourceDiscovery,SourceObservation
    from fats_news.core.models import Article,SourceKind
    from datetime import timedelta
    node="https://aawsat.com/node/5349807"
    alias="https://aawsat.com/%D8%A7%D9%84%D8%B9%D8%A7%D9%84%D9%85/5349807-%D8%AE%D8%A8%D8%B1"
    other="https://example.com/node/5349807"
    assert article_identity(node)==article_identity(alias)
    assert article_identity(other)==other
    assert article_identity(alias+"?x=1")==alias+"?x=1"
    assert article_identity("https://english.aawsat.com/node/5349807")!="https://aawsat.com/node/5349807"
    a=Article(node,title="same",published_at=NOW)
    b=Article(alias,title="same",published_at=NOW)
    assert merge_identity([b])[0].url==alias
    assert [x.url for x in merge_identity([a,b])]==[node]
    conflicting=Article(alias,title="same",published_at=NOW-timedelta(minutes=2))
    result=merge_identity([a,conflicting])
    assert len(result)==1 and result[0].published_at is None
    assert result[0].metadata["publication_conflict"]
    feed="https://aawsat.com/feed"
    home="https://aawsat.com/"
    discovery=SourceDiscovery(articles=[a,b],source_articles={feed:[a],home:[b]},
        observations=[SourceObservation(url=feed,kind=SourceKind.RSS,success=True),
                      SourceObservation(url=home,kind=SourceKind.HTML_LISTING,success=True)])
    normalized=normalize_discovery(discovery,now=NOW,hours=24)
    assert len(normalized.articles)==1
    assert normalized.source_articles[home][0].url==node
    assert normalized.observations[1].recent_articles==1


@pytest.mark.asyncio
async def test_aawsat_alias_overlap_eliminates_article_fetches_and_redundant_homepage():
    from fats_news.discovery.article_identity import normalize_discovery
    from fats_news.discovery.sources import discover_sources
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.core.client import HTTPClient
    from fats_news.core.models import ScanMetrics
    from fats_news.brain.site_learning import choose_profile,confirmed_map
    from datetime import timedelta
    from email.utils import format_datetime
    from urllib.parse import quote
    root="https://aawsat.com/"
    feed_url=root+"feed"
    ids=list(range(5349800,5349823))
    rss_items=[(i,NOW-timedelta(minutes=5+j)) for j,i in enumerate(ids)]
    rss_items.append((5349000,NOW-timedelta(hours=30)))
    rss="<rss><channel>"+"".join(
        f"<item><title>Story {i}</title><link>{root}node/{i}</link><pubDate>{format_datetime(stamp,usegmt=True)}</pubDate></item>"
        for i,stamp in rss_items)+"</channel></rss>"
    html="<html><body><main>"+"".join(
        f'<h2><a href="/{quote("العالم")}/{i}-{quote("خبر")}">Story {i}</a></h2>' for i in ids)+"</main></body></html>"
    calls=[]
    async def handler(req):
        url=str(req.url)
        calls.append(url)
        if url==feed_url:
            return httpx.Response(200,text=rss)
        if url==root:
            return httpx.Response(200,text=html)
        raise AssertionError("Duplicate alias request: "+url)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        raw=await discover_sources(client,[feed_url,root],AccessPolicy(root_url=root,allowed=True),
            now=NOW,hours=24,follow_indexes=False,html_listing_urls={root},reuse_known_dates=True)
    assert sorted(calls)==sorted([feed_url,root])
    assert len({a.url for a in raw.articles})==47
    normalized=normalize_discovery(raw,now=NOW,hours=24)
    assert len(normalized.articles)==24
    assert len(confirmed_map(normalized,24,NOW))==23
    profile=choose_profile(root,normalized,24,NOW,ScanMetrics(),None,None)
    assert [p.url for p in profile.primary_sources]==[feed_url]


@pytest.mark.asyncio
async def test_deep_training_activates_html_plan_without_repeated_cost_experiments(tmp_path, monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.brain.models import SiteProfile, SourcePlan
    from fats_news.brain.coverage import ValidationResult
    from fats_news.core.models import SourceKind, ScanMetrics, DiscoveryReport, ScanMode
    from fats_news.brain.planner import ExecutionPlan
    from fats_news.discovery.sources import SourceDiscovery, SourceObservation
    from fats_news.parsers.registry import ParserRegistry
    rows = ParserRegistry().parse(feed().encode(), FEED).articles
    reference = SourceDiscovery(articles=rows, source_articles={ROOT: rows},
        observations=[SourceObservation(url=ROOT, success=True, kind=SourceKind.HTML_LISTING,
            parser_id="html_listing", parser_version=1, articles_found=4, dated_articles=4, recent_articles=2)],
        truncated=True)
    async def explore(*args, **kwargs):
        return reference, ScanMetrics(), ROOT, None, None, False
    monkeypatch.setattr(sl, "explore", explore)
    profile = SiteProfile(ROOT, learned_window_hours=24, sources=(
        SourcePlan(ROOT, SourceKind.HTML_LISTING, "html_listing", observed_window_hours=125, date_quality=1),))
    monkeypatch.setattr(sl, "choose_profile", lambda *args: profile)
    calls = []
    async def replay(profile, hours, now, **kwargs):
        calls.append(kwargs)
        report = DiscoveryReport(ROOT,now,hours,articles=sl.result_articles(reference,hours,now),
            metrics=ScanMetrics(http_requests=42))
        result = sl.EngineResult(report,ExecutionPlan(mode=ScanMode.FAST),
            validation=ValidationResult(valid=True,requires_recovery=False))
        return result,reference,None,True
    monkeypatch.setattr(sl,"replay",replay)
    evidence = await sl.train_site(ROOT, (24,), path=tmp_path/"study.sqlite3", now=NOW,
        deep=True, accept_provisional=True)
    assert evidence["windows"][0]["activated"], evidence
    assert len(calls)==1
    assert evidence["windows"][0]["replay_metrics"]["http_requests"]==42


@pytest.mark.asyncio
async def test_zero_article_budget_still_parses_current_listing_and_feed():
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        if str(req.url)==ROOT:
            return httpx.Response(200,text='<html><body><a href="/news/recent">Recent story</a><a href="/news/unknown">Unknown story</a></body></html>')
        raise AssertionError("Zero article budget must not fetch: "+str(req.url))
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),
        SourcePlan(ROOT,SourceKind.HTML_LISTING,"html_listing")))
    result,discovery,_,_=await replay(profile,24,NOW,transport=httpx.MockTransport(handler),article_budget=0)
    assert len(calls)==3
    assert len(result.report.confirmed)==2
    assert any(o.kind==SourceKind.HTML_LISTING for o in discovery.observations)


@pytest.mark.asyncio
async def test_incremental_metadata_uses_only_fresh_advertised_urls(tmp_path):
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    from fats_news.brain.site_learning import replay
    from datetime import timedelta
    cache=tmp_path/"metadata.sqlite3"
    item=ROOT+"news/unique"
    calls=[]
    advertised=True
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==FEED:
            return httpx.Response(200,text=feed())
        if url==ROOT:
            body='<html><body><a href="/news/unique">Unique story</a></body></html>' if advertised else "<html><body>Empty</body></html>"
            return httpx.Response(200,text=body)
        assert url==item
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:45:00Z"></head><body><h1>Unique story</h1></body></html>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),
        SourcePlan(ROOT,SourceKind.HTML_LISTING,"html_listing")))
    transport=httpx.MockTransport(handler)
    first,_,_,_=await replay(profile,24,NOW,transport=transport,cache_path=cache)
    assert item in calls and any(a.url==item for a in first.report.confirmed)
    assert cache.exists()
    calls.clear()
    second,_,_,_=await replay(profile,24,NOW+timedelta(minutes=1),transport=transport,cache_path=cache)
    assert item not in calls and any(a.url==item for a in second.report.confirmed)
    assert second.report.diagnostic_counts["metadata_cache_hits"]==1
    advertised=False
    calls.clear()
    third,_,_,_=await replay(profile,24,NOW+timedelta(minutes=2),transport=transport,cache_path=cache)
    assert item not in calls and not any(a.url==item for a in third.report.articles)
    advertised=True
    calls.clear()
    await replay(profile,24,NOW+timedelta(hours=7),transport=transport,cache_path=cache)
    assert item in calls


def test_metadata_cache_honors_no_store_and_current_robots(tmp_path):
    from fats_news.discovery.metadata_cache import MetadataCache
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.core.models import Article
    from fats_news.core.client import HTTPResponse
    from urllib.robotparser import RobotFileParser
    url=ROOT+"news/1"
    item=Article(url,published_at=NOW,metadata={"publication_evidence":[
        {"field":"jsonld:datePublished","value":NOW.isoformat()}]})
    path=tmp_path/"cache.sqlite3"
    cache=MetadataCache(path,ROOT,None,None,NOW)
    allowed=AccessPolicy(root_url=ROOT,allowed=True)
    cache.record(url,HTTPResponse(url,200,httpx.Headers({"cache-control":"no-store"}),b""),item,allowed)
    cache.flush()
    assert not path.exists()
    cache.record(url,HTTPResponse(url,200,httpx.Headers(),b""),item,allowed)
    cache.flush()
    assert len(cache.get_many([url],allowed))==1
    robots=RobotFileParser()
    robots.parse(["User-agent: *","Disallow: /news/"])
    assert cache.get_many([url],AccessPolicy(root_url=ROOT,allowed=True,robots=robots))==[]
    assert MetadataCache(path,ROOT,"Asia/Baku",None,NOW).get_many([url],allowed)==[]


@pytest.mark.asyncio
async def test_failed_retraining_keeps_partial_and_reports_inventory(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.brain.models import SiteProfile,SourcePlan,PlanRole
    from fats_news.core.models import SourceKind,ScanMetrics
    from fats_news.discovery.sources import SourceDiscovery
    from datetime import timedelta
    db=tmp_path/"study.sqlite3"
    profile=SiteProfile(ROOT,learned_window_hours=72,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss",role=PlanRole.PRIMARY),))
    proof={"status":"partial_saved","activated":False,"primary_sources":[FEED]}
    sl.persist_study(db,ROOT,NOW,{"source_memory":[{"url":FEED,"kind":"rss","success":True}]},[],[(72,profile,proof)])
    async def fail(*args,**kwargs):
        return SourceDiscovery(errors=["robots.txt: ConnectTimeout"],truncated=True),ScanMetrics(),ROOT,None,None,True
    monkeypatch.setattr(sl,"explore",fail)
    report=await sl.train_site(ROOT,(1,24,72),path=db,now=NOW+timedelta(minutes=1),accept_provisional=True)
    assert report["restricted"] and report["reference_warnings"]==["robots.txt: ConnectTimeout"]
    assert report["source_memory_preserved"]
    assert sl.lookup_partial_plan(ROOT,72,db)[0].site_url==ROOT
    assert sl.stored_plan_inventory(db)[0]["mode"]=="partial"


@pytest.mark.asyncio
async def test_warm_cache_occupies_original_ranked_slots(tmp_path,monkeypatch):
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    from datetime import timedelta
    monkeypatch.setenv("FAST_NEWS_MAX_ARTICLE_REQUESTS","2")
    cache=tmp_path/"metadata.sqlite3"
    calls=[]
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==FEED:
            return httpx.Response(200,text=feed())
        if url==ROOT:
            return httpx.Response(200,text="<html><body>"+"".join(f'<h2><a href="/news/item-{i}">Unique news article {i}</a></h2>' for i in range(8))+"</body></html>")
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:45:00Z"></head><body><h1>Unique story</h1></body></html>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),SourcePlan(ROOT,SourceKind.HTML_LISTING,"html_listing")))
    transport=httpx.MockTransport(handler)
    cold,_,_,_=await replay(profile,24,NOW,transport=transport,cache_path=cache)
    assert len(calls)==5
    calls.clear()
    warm,_,_,_=await replay(profile,24,NOW+timedelta(minutes=1),transport=transport,cache_path=cache)
    assert len(calls)==3
    assert {a.url for a in cold.report.confirmed}=={a.url for a in warm.report.confirmed}
    assert warm.report.diagnostic_counts["metadata_cache_hits"]==2


@pytest.mark.asyncio
async def test_batch_isolates_publishers_and_deduplicates(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    import asyncio
    active=peak=0
    async def fake(target,windows,**kwargs):
        nonlocal active,peak
        active+=1
        peak=max(peak,active)
        try:
            await asyncio.sleep(.01)
            if "bad" in target:
                raise ValueError("test failure")
            return {"origin":target,"windows":[{"hours":h,"activated":True} for h in windows]}
        finally:
            active-=1
    monkeypatch.setattr(sl,"train_site",fake)
    result=await sl.batch_sites([ROOT,ROOT,"https://bad.example/","https://other.example/"],(24,),
        path=tmp_path/"batch.sqlite3",workers=2)
    assert result["publishers"]==3 and result["errors"]==1
    assert result["healthy_or_activated"]==2 and peak==2


def test_compact_batch_keeps_status_and_metrics():
    from fats_news.brain.site_learning import compact_batch
    result=compact_batch({"publishers":1,"results":[{"origin":ROOT,"windows":[{
        "hours":24,"activated":True,"status":"provisional_activated","replay_metrics":{"http_requests":3,"duration_ms":123.456},
        "observed_recall":1.0,"excluded_from_normal_scan":[{"url":"verbose"}]}]}]})
    row=result["results"][0]["windows"][0]
    assert row["http_requests"]==3 and row["duration_ms"]==123.46
    assert row["activated"] and row["observed_recall"]==1.0
    assert "excluded_from_normal_scan" not in row


@pytest.mark.asyncio
async def test_independent_release_gate_rejects_incomplete_reference(tmp_path,monkeypatch):
    import importlib.util
    from pathlib import Path
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import Article,SourceKind,ScanMetrics,DiscoveryReport
    from fats_news.discovery.sources import SourceDiscovery
    from types import SimpleNamespace
    spec=importlib.util.spec_from_file_location("site_learn_acceptance",Path(__file__).resolve().parents[1]/"tools/site_learn_acceptance.py")
    gate=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(SourcePlan(FEED,SourceKind.RSS,"rss"),))
    monkeypatch.setattr(gate,"lookup_plan",lambda *a:((profile,{}),{}))
    article=Article(ROOT+"news/1",published_at=NOW)
    reference=SourceDiscovery(articles=[article],truncated=True)
    async def explore(*args,**kw):
        return reference,ScanMetrics(),ROOT,None,None,False
    async def replay(*args,**kw):
        assert "cache_path" not in kw
        report=DiscoveryReport(ROOT,NOW,24,articles=[article],metrics=ScanMetrics(http_requests=2,duration_ms=100))
        return SimpleNamespace(report=report),SourceDiscovery(articles=[article]),None,True
    monkeypatch.setattr(gate,"explore",explore)
    monkeypatch.setattr(gate,"replay",replay)
    result=await gate.check_site(ROOT,24,path=tmp_path/"db",now=NOW)
    assert result["observed_recall"]==1.0 and not result["pass"]
    assert not result["checks"]["reference_usable"]


@pytest.mark.asyncio
async def test_dynamic_archive_follows_current_advertised_family(tmp_path):
    from fats_news.brain.site_learning import replay,replayable_profile
    from fats_news.brain.models import SiteProfile,SourcePlan,PlanRole
    from fats_news.core.models import SourceKind
    from datetime import timedelta
    from xml.sax.saxutils import escape
    index=ROOT+"sitemap.xml"
    old=ROOT+"news-202611.xml"
    current=ROOT+"news-202612.xml"
    next_month=ROOT+"news-202701.xml"
    unrelated=ROOT+"sports-202612.xml"
    calls=[]
    def handler(req):
        u=str(req.url)
        calls.append(u)
        if u==ROOT+"robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if u==index:
            return httpx.Response(200,text="<sitemapindex>"+"".join("<sitemap><loc>"+escape(v)+"</loc></sitemap>" for v in [old,current,next_month,unrelated])+"</sitemapindex>")
        assert u==current
        rows=[("recent",NOW-timedelta(minutes=20)),("boundary",NOW-timedelta(hours=30))]
        xml='<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'+"".join(
            f"<url><loc>{ROOT}news/{name}</loc><news:news><news:publication_date>{stamp.isoformat()}</news:publication_date><news:title>{name}</news:title></news:news></url>"
            for name,stamp in rows)+"</urlset>"
        return httpx.Response(200,text=xml)
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(old,SourceKind.NEWS_SITEMAP,"news_xml",parent_url=index,relation="sitemap_child"),
        SourcePlan(index,SourceKind.SITEMAP_INDEX,"sitemap_index",role=PlanRole.INVENTORY)))
    assert replayable_profile(profile)
    result,_,reason,horizon=await replay(profile,24,NOW,transport=httpx.MockTransport(handler))
    assert reason is None and horizon, result.report.errors
    assert len(result.report.confirmed)==1
    assert calls==[ROOT+"robots.txt",index,current]
    assert profile.primary_sources[0].url==old


def test_cloudflare_utility_url_is_not_article_candidate():
    from fats_news.discovery.article_candidates import is_candidate
    assert not is_candidate(ROOT+"cdn-cgi/l/email-protection",ROOT)
    assert is_candidate(ROOT+"news/real",ROOT)


@pytest.mark.asyncio
async def test_numbered_news_family_reads_every_current_sibling():
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan,PlanRole
    from fats_news.core.models import SourceKind
    from datetime import timedelta
    index=ROOT+"news-index.xml"
    old=ROOT+"news-sitemap-9.xml"
    first=ROOT+"news-sitemap-1.xml"
    second=ROOT+"news-sitemap-2.xml"
    calls=[]
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if url==ROOT+"robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==index:
            return httpx.Response(200,text="<sitemapindex>"+"".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in (first,second))+"</sitemapindex>")
        assert url in (first,second)
        stamp=NOW-timedelta(minutes=30) if url==first else NOW-timedelta(hours=30)
        return httpx.Response(200,text=f'<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url><loc>{ROOT}news/{1 if url==first else 2}</loc><news:news><news:publication_date>{stamp.isoformat()}</news:publication_date></news:news></url></urlset>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(old,SourceKind.NEWS_SITEMAP,"news_xml",parent_url=index,relation="sitemap_child"),
        SourcePlan(index,SourceKind.SITEMAP_INDEX,"sitemap_index",role=PlanRole.INVENTORY)))
    result,_,reason,horizon=await replay(profile,24,NOW,transport=httpx.MockTransport(handler))
    assert reason is None and horizon,result.report.errors
    assert len(result.report.confirmed)==1
    assert set(calls)=={ROOT+"robots.txt",index,first,second}


def test_legacy_brain_replay_is_bounded_and_disabled_after_restriction(tmp_path):
    from fats_news.brain.site_learning import lookup_legacy_replay
    from fats_news.brain.store import BrainStore
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    db=tmp_path/"brain.sqlite3"
    assert lookup_legacy_replay(ROOT,24,{"restricted":False},brain_path=db) is None
    assert not db.exists()
    BrainStore(db).save(SiteProfile(ROOT,learned_window_hours=24,sources=(SourcePlan(FEED,SourceKind.RSS,"rss"),)))
    assert lookup_legacy_replay(ROOT,24,{"restricted":False},brain_path=db)[1]["status"]=="legacy_brain_partial"
    assert lookup_legacy_replay(ROOT,72,{"restricted":False},brain_path=db) is None
    assert lookup_legacy_replay(ROOT,24,{"restricted":True},brain_path=db) is None
    assert lookup_legacy_replay(ROOT,24,{"windows":[{"status":"learned_resource_limit"}]},brain_path=db) is None


def test_conflicts_outside_window_do_not_block_but_stay_unknown():
    from fats_news.brain.site_learning import relevant_conflict,result_articles,assessment
    from fats_news.discovery.sources import SourceDiscovery
    from fats_news.core.models import Article
    from datetime import timedelta
    a=Article(ROOT+"news/old",metadata={"publication_conflict":True,"publication_candidates":[
        (NOW-timedelta(hours=30)).isoformat(),(NOW-timedelta(hours=31)).isoformat()]})
    assert not relevant_conflict(a,24,NOW)
    assert relevant_conflict(a,72,NOW)
    assert result_articles(SourceDiscovery(articles=[a]),24,NOW)[0].date_status.value=="UNKNOWN_DATE"
    b=Article(a.url,published_at=NOW-timedelta(hours=30))
    assert assessment(SourceDiscovery(articles=[a]),SourceDiscovery(articles=[b]),72,NOW)["date_conflicts"]==1


@pytest.mark.asyncio
async def test_replay_corroborates_conflicting_explicit_dates():
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    second=ROOT+"second.xml"
    article=ROOT+"news/recent"
    calls=[]
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==FEED:
            return httpx.Response(200,text=feed())
        if url==second:
            return httpx.Response(200,text=feed().replace("16:30:00","16:35:00"))
        assert url==article
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:30:00Z"></head><body><h1>Recent story</h1></body></html>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),SourcePlan(second,SourceKind.RSS,"rss")))
    result,discovery,reason,horizon=await replay(profile,24,NOW,transport=httpx.MockTransport(handler))
    assert reason is None and horizon,result.report.errors
    assert article in calls
    assert result.report.diagnostic_counts["resolved_publication_conflicts"]==1
    item=next(a for a in result.report.confirmed if a.url==article)
    assert item.metadata["publication_conflict_resolved"]
    assert next(a for a in discovery.articles if a.url==article).metadata["publication_conflict"]
    assert len(result.report.confirmed)==2


@pytest.mark.asyncio
async def test_conflict_verification_budget_survives_exhausted_listing_slots():
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    second=ROOT+"second.xml"
    article=ROOT+"news/recent"
    calls=[]
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==FEED:
            return httpx.Response(200,text=feed())
        if url==second:
            return httpx.Response(200,text=feed().replace("16:30:00","16:35:00"))
        assert url==article
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:30:00Z"></head><body><h1>Recent story</h1></body></html>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),SourcePlan(second,SourceKind.RSS,"rss")))
    result,_,reason,horizon=await replay(profile,24,NOW,transport=httpx.MockTransport(handler),article_budget=0)
    assert reason is None and horizon
    assert calls.count(article)==1
    assert result.report.diagnostic_counts["resolved_publication_conflicts"]==1


@pytest.mark.asyncio
async def test_unresolved_conflict_can_save_only_explicit_partial(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import Article,SourceKind,ScanMetrics
    from fats_news.discovery.sources import SourceDiscovery,SourceObservation
    from fats_news.parsers.merge import merge_articles
    from datetime import timedelta
    second=ROOT+"second.xml"
    rows=[Article(ROOT+"news/recent",published_at=NOW-timedelta(minutes=30),
        metadata={"source_document":FEED,"publication_field":"rss:pubDate"}),
        Article(ROOT+"news/day",published_at=NOW-timedelta(hours=7)),
        Article(ROOT+"news/older",published_at=NOW-timedelta(hours=53)),
        Article(ROOT+"news/boundary",published_at=NOW-timedelta(hours=125))]
    other=[Article(rows[0].url,published_at=NOW-timedelta(minutes=25),
        metadata={"source_document":second,"publication_field":"rss:pubDate"})]+rows[1:]
    ref=SourceDiscovery(articles=merge_articles(rows+other),source_articles={FEED:rows,second:other},
        observations=[SourceObservation(url=u,success=True,kind=SourceKind.RSS,parser_id="rss",parser_version=1)
                      for u in (FEED,second)],truncated=True)
    async def explore(*args,**kwargs):
        return ref,ScanMetrics(),ROOT,None,None,False
    monkeypatch.setattr(sl,"explore",explore)
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),SourcePlan(second,SourceKind.RSS,"rss")))
    monkeypatch.setattr(sl,"choose_profile",lambda *args:profile)
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        if str(req.url)==second:
            return httpx.Response(200,text=feed().replace("16:30:00","16:35:00"))
        # Third date cannot resolve the observed conflict.
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:40:00Z"></head><body><h1>Recent story</h1></body></html>')
    transport=httpx.MockTransport(handler)
    db=tmp_path/"study.sqlite3"
    study=await sl.train_site(ROOT,(24,),path=db,now=NOW,accept_provisional=True,transport=transport)
    w=study["windows"][0]
    assert w["partial_saved"] and w["partial_conflict_quarantine"] and not w["activated"],w
    assert w["reference_conflict_diagnostics"]["timestamp_difference_seconds"]=={"300":1}
    assert sl.lookup_plan(ROOT,24,db)[0] is None
    profile,_=sl.lookup_partial_plan(ROOT,24,db)
    result,_,reason,_=await sl.replay(profile,24,NOW,transport=transport)
    assert reason=="learned_plan_needs_revalidation"
    assert len(result.report.confirmed)==1
    assert next(a for a in result.report.articles if a.url==rows[0].url).date_status.value=="UNKNOWN_DATE"
    sl.mark_partial(result)
    assert result.report.status=="learned_partial_results" and result.report.incomplete
    await sl.train_site(ROOT,(24,),path=db,now=NOW,accept_provisional=False,transport=transport)
    assert sl.lookup_partial_plan(ROOT,24,db) is None


def test_article_precision_consensus_survives_merge_but_not_real_conflict():
    from fats_news.parsers.article import parse_article_html
    from fats_news.parsers.merge import merge_articles
    from fats_news.core.models import Article
    from datetime import timedelta
    url=ROOT+"news/precision"
    body=b'<html><head><script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-12-06T16:30:00.123Z"}</script><meta property="article:published_time" content="2026-12-06T16:30:00Z"></head><body><h1>Story</h1></body></html>'
    a=parse_article_html(body,url)
    assert a.published_at.microsecond==123000
    assert len(a.metadata["publication_evidence"])==2
    assert merge_articles([a])[0].published_at==a.published_at
    assert merge_articles([a,Article(url,published_at=a.published_at.replace(microsecond=0))])[0].published_at==a.published_at
    contradictory=merge_articles([a,Article(url,published_at=a.published_at+timedelta(seconds=31))])[0]
    assert contradictory.published_at is None and contradictory.metadata["publication_conflict"]
    b=parse_article_html(body.replace(b'16:30:00Z',b'16:30:00.456Z'),url)
    assert b.published_at is None and b.metadata["publication_conflict"]


@pytest.mark.asyncio
async def test_page_precision_can_corroborate_second_aligned_feed_candidate():
    from fats_news.brain.site_learning import replay
    from fats_news.brain.models import SiteProfile,SourcePlan
    from fats_news.core.models import SourceKind
    second=ROOT+"second.xml"
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if str(req.url)==FEED:
            return httpx.Response(200,text=feed())
        if str(req.url)==second:
            return httpx.Response(200,text=feed().replace("16:30:00","16:35:00"))
        assert str(req.url)==ROOT+"news/recent"
        return httpx.Response(200,text='<html><head><meta property="article:published_time" content="2026-12-06T16:30:00.123Z"></head><body><h1>Story</h1></body></html>')
    profile=SiteProfile(ROOT,learned_window_hours=24,sources=(
        SourcePlan(FEED,SourceKind.RSS,"rss"),SourcePlan(second,SourceKind.RSS,"rss")))
    result,_,reason,horizon=await replay(profile,24,NOW,transport=httpx.MockTransport(handler))
    assert reason is None and horizon,result.report.errors
    item=next(a for a in result.report.confirmed if a.url==ROOT+"news/recent")
    assert item.published_at.microsecond==123000
    assert item.metadata["publication_resolution"]["method"]=="explicit_article_precision_corroboration"


def test_conflict_diagnostics_preserves_signed_subsecond_offsets():
    from fats_news.brain.site_learning import conflict_diagnostics
    from fats_news.discovery.sources import SourceDiscovery
    from fats_news.core.models import Article
    from fats_news.parsers.merge import merge_articles
    from datetime import timedelta
    first=NOW-timedelta(minutes=10)
    second=first+timedelta(microseconds=123000)
    url=ROOT+"news/precision"
    rows=[Article(url,published_at=first,metadata={"publication_field":"pubDate"}),
          Article(url,published_at=second,metadata={"publication_field":"jsonld:datePublished"})]
    result=conflict_diagnostics(SourceDiscovery(articles=merge_articles(rows)),24,NOW)
    assert result["timestamp_difference_microseconds"]=={"123000":1}
    assert result["field_pair_offsets"]==[{"from":"jsonld:datePublished","to":"pubDate","difference_microseconds":-123000,"articles":1}]


def test_unlearned_fallback_never_retries_access_or_resource_stops():
    from fats_news.brain.site_learning import safe_unlearned_fallback
    assert safe_unlearned_fallback({"restricted":False,"windows":[{"hours":24,"status":"no_verified_recent_source"}]},24)
    for status in ("previous_stage_stopped","learned_resource_limit","learned_access_restricted","learned_source_policy_changed"):
        assert not safe_unlearned_fallback({"restricted":False,"windows":[{"hours":24,"status":status}]},24)
    assert not safe_unlearned_fallback({"restricted":True,"windows":[{"hours":24,"status":"no_verified_recent_source"}]},24)


@pytest.mark.asyncio
async def test_deep_learning_verifies_undated_feed_items_before_html(tmp_path,monkeypatch):
    from fats_news.brain.site_learning import explore,confirmed_map
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    calls=[]
    def handler(req):
        url=str(req.url)
        calls.append(url)
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if url==ROOT:
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>')
        if url==FEED:
            return httpx.Response(200,text='<rss><channel><item><title>Undated story</title><link>'+ROOT+'news/recent</link></item></channel></rss>')
        if url==ROOT+"news/recent":
            return httpx.Response(200,text='<html><head><meta property="article:published_time" content="2026-12-06T16:30:00Z"></head><h1>Undated story</h1></html>')
        return httpx.Response(404)
    result,_,_,_,_,restricted=await explore(ROOT,24,NOW,deep=True,transport=httpx.MockTransport(handler))
    assert not restricted
    assert ROOT+"news/recent" in confirmed_map(result,24,NOW)
    assert calls.count(ROOT+"news/recent")==1


def test_date_diagnostics_keeps_raw_clock_without_article_url():
    from fats_news.brain.site_learning import date_diagnostics
    from fats_news.discovery.sources import SourceDiscovery,SourceObservation
    from fats_news.core.models import Article,SourceKind
    article=Article(ROOT+"news/private-example",metadata={"publication_raw":"Sun, 06 Dec 2026 14:47:00","publication_field":"pubDate"})
    result=date_diagnostics(SourceDiscovery(source_articles={FEED:[article]},observations=[SourceObservation(url=FEED,kind=SourceKind.RSS)]))
    assert result==[{"source":FEED,"undated":1,"fields":{"pubDate":1},"raw_date_examples":["Sun, 06 Dec 2026 14:47:00"]}]


@pytest.mark.asyncio
async def test_restricted_learning_exports_observed_results_without_activating_or_persisting_urls(tmp_path,monkeypatch):
    import sqlite3
    from fats_news.brain import site_learning as sl
    from fats_news.discovery.sources import SourceDiscovery
    from fats_news.core.models import Article,ScanMetrics
    from datetime import timedelta
    url=ROOT+"news/already-observed"
    async def explore(*args,**kwargs):
        return SourceDiscovery(articles=[Article(url,published_at=NOW-timedelta(minutes=10))],
            errors=["HTTP 429"],truncated=True),ScanMetrics(),ROOT,None,None,True
    monkeypatch.setattr(sl,"explore",explore)
    path=tmp_path/"study.sqlite3"
    output=await sl.train_site(ROOT,(24,),now=NOW,path=path,accept_provisional=True,include_results=True)
    assert output["restricted"] and not output["windows"][0]["activated"]
    assert output["windows"][0]["reference_count"]==1
    assert output["reference_results"][0]["url"]==url
    assert sl.lookup_plan(ROOT,24,path)[0] is None
    assert sl.lookup_partial_plan(ROOT,24,path) is None
    with sqlite3.connect(path) as db:
        assert url not in "\n".join(db.iterdump())


@pytest.mark.parametrize("hours,valid,execution,expected",[
    (24, {"low_date_quality:https://publisher.example.com/feed"}, {"low_date_quality:https://publisher.example.com/feed"}, True),
    (24, {"low_date_quality:https://publisher.example.com/feed"}, {"publication_conflict"}, True),
    (24, {"failed_primary_sources"}, {"low_date_quality:https://publisher.example.com/feed"}, False),
    (24, {"source_structure_changed"}, set(), False),
    (24, set(), {"missing_or_failed_planned_source"}, False),
    (24, set(), {"learned_access_restricted"}, False),
    (72, {"low_date_quality:https://publisher.example.com/feed"}, set(), False),
])
def test_partial_date_quality_gate(hours,valid,execution,expected):
    from fats_news.brain.site_learning import partial_reasons_allowed
    assert partial_reasons_allowed(valid,execution,hours=hours) is expected


@pytest.mark.asyncio
async def test_learning_pacing_serializes_www_and_apex_across_clients():
    import asyncio
    import time
    from fats_news.brain.site_learning import PacingState, SiteLearningClient
    pacing = PacingState(min_delay=.01)
    starts = []
    in_flight = 0
    peak = 0
    async def handler(req):
        nonlocal in_flight, peak
        starts.append(time.monotonic())
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(.005)
        in_flight -= 1
        return httpx.Response(200, text="ok")
    transport = httpx.MockTransport(handler)
    async with SiteLearningClient(transport=transport, pacing=pacing) as first:
        async with SiteLearningClient(transport=transport, pacing=pacing) as second:
            await asyncio.gather(first.get(ROOT+"a"), second.get("https://www.publisher.example.com/b"),
                                 first.get(ROOT+"c"))
    assert peak == 1 and len(starts) == 3
    assert all(b-a >= .01 for a,b in zip(starts,starts[1:]))


def test_learned_browser_route_never_overrides_restriction_or_window():
    from fats_news.brain.site_learning import learned_browser_root
    study={"canonical_origin":ROOT,"browser_status":"browser_results","restricted":False,
           "windows":[{"hours":24,"status":"browser_required"}]}
    assert learned_browser_root(ROOT,24,study)==ROOT
    assert learned_browser_root(ROOT,72,study) is None
    assert learned_browser_root(ROOT,24,{**study,"restricted":True}) is None
    assert learned_browser_root("https://different.example.com/",24,study) is None


@pytest.mark.asyncio
async def test_browser_only_observation_saves_no_http_plan(tmp_path,monkeypatch):
    from fats_news.brain import site_learning as sl
    from fats_news.core.models import Article, ScanMetrics
    from fats_news.discovery.sources import SourceDiscovery
    from datetime import timedelta
    async def explore(*a,**kw):
        return SourceDiscovery(articles=[Article(ROOT+"news/rendered",published_at=NOW-timedelta(minutes=10))],
            browser_status="browser_results",browser_only=True,truncated=True),ScanMetrics(),ROOT,None,None,False
    monkeypatch.setattr(sl,"explore",explore)
    path=tmp_path/"study.sqlite3"
    study=await sl.train_site(ROOT,(24,),path=path,now=NOW,accept_provisional=True)
    assert study["windows"][0]["status"]=="browser_required"
    assert sl.learned_browser_root(ROOT,24,study)==ROOT
    assert sl.lookup_plan(ROOT,24,path)[0] is None
    assert sl.lookup_partial_plan(ROOT,24,path) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped",[False,True])
async def test_browser_learning_replays_only_public_observed_structured_source(stopped):
    from fats_news.brain.site_learning import browser_learning_probe,SiteLearningClient,confirmed_map
    from fats_news.discovery.sources import SourceDiscovery
    from fats_news.discovery.homepage import AccessPolicy
    from datetime import timedelta
    endpoint=ROOT+"latest.json"
    # Generic JSON inference requires at least three distinct article records.
    rows=[{"url":ROOT+f"news/rendered-{i}","publishedAt":int((NOW-timedelta(minutes=5+i)).timestamp()*1000),
           "title":f"Rendered news {i}"} for i in range(3)]
    payload=json.dumps(rows).encode()
    calls=[]
    async def renderer(*a,**kw):
        return b"<html><body></body></html>",[(endpoint,payload)],[],stopped
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if str(req.url)==endpoint:
            return httpx.Response(200,content=payload,headers={"content-type":"application/json"})
        assert str(req.url)==ROOT
        return httpx.Response(200,text="<html></html>",headers={"content-type":"text/html"})
    transport=httpx.MockTransport(handler)
    async with SiteLearningClient(transport=transport,retries=0) as client:
        out=await browser_learning_probe(client,AccessPolicy(ROOT,allowed=True),SourceDiscovery(),
            24,NOW,renderer=renderer,transport=transport)
        assert client.metrics.http_requests==len(calls)
    if stopped:
        assert out.browser_status=="browser_access_restricted"
        assert endpoint not in calls and not out.articles
    else:
        assert out.browser_status=="browser_results" and not out.browser_only
        assert endpoint in calls and endpoint in out.source_articles
        assert len(confirmed_map(out,24,NOW))==3


@pytest.mark.asyncio
@pytest.mark.parametrize("host,full_horizon,primary_listing,expect_article", [
    ("www.iranintl.com",True,False,False),
    ("www.iranintl.com",False,False,True),
    ("www.iranintl.com",True,True,True),
    ("publisher.example.com",True,False,True),
])
async def test_iranintl_only_defers_speculative_corroboration_listing_checks(host,full_horizon,primary_listing,expect_article):
    from fats_news.brain.models import SiteProfile, SourcePlan, PlanRole
    from fats_news.core.models import SourceKind
    from fats_news.discovery.sources import discover_sources
    from fats_news.discovery.homepage import AccessPolicy
    from fats_news.core.client import HTTPClient
    root="https://"+host+"/"
    sitemap=root+"sitemap-news.xml"
    recent=root+"202612060001"
    older=root+"202612050002"
    candidate=root+"202612060003"
    date="2026-12-05T12:00:00Z" if full_horizon else "2026-12-06T12:00:00Z"
    xml='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'+''.join(
        f'<url><loc>{url}</loc><news:news><news:publication_date>{stamp}</news:publication_date><news:title>News</news:title></news:news></url>'
        for url,stamp in [(recent,"2026-12-06T16:30:00Z"),(older,date)])+'</urlset>'
    calls=[]
    def handler(req):
        url=str(req.url); calls.append(url)
        if url==sitemap:
            return httpx.Response(200,text=xml,headers={"content-type":"application/xml"})
        if url==root:
            return httpx.Response(200,text=f'<html><body><a href="{candidate}">Another possible news article</a></body></html>',headers={"content-type":"text/html"})
        assert url==candidate
        return httpx.Response(200,text='<html><head><meta property="og:type" content="article"><meta property="article:published_time" content="2026-12-06T16:45:00Z"></head><body><h1>Story</h1></body></html>',headers={"content-type":"text/html"})
    profile=SiteProfile(root,learned_window_hours=24,sources=(
        SourcePlan(sitemap,SourceKind.NEWS_SITEMAP,"news_sitemap"),
        SourcePlan(root,SourceKind.HTML_LISTING,"html_listing",
            role=PlanRole.PRIMARY if primary_listing else PlanRole.FALLBACK,
            coverage_groups=("publication:corroboration",))))
    async with HTTPClient(transport=httpx.MockTransport(handler),retries=0) as client:
        out=await discover_sources(client,[sitemap,root],AccessPolicy(root,allowed=True),
            hours=24,now=NOW,follow_indexes=False,html_profile=profile,reuse_known_dates=True)
    assert recent in {r.url for r in out.articles if r.published_at is not None}
    assert (candidate in calls)==expect_article
    if not expect_article:
        assert out.truncated and any("speculative homepage" in x for x in out.errors)
