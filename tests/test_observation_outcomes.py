from datetime import datetime,timezone,timedelta
import httpx
import pytest
from fats_news.brain.store import BrainStore
from fats_news.engine import NewsEngine
from fats_news.core.models import DiscoveryReport,Article,DateStatus

ROOT="https://quiet.example/"
NOW=datetime(2026,12,6,17,tzinfo=timezone.utc)

@pytest.mark.asyncio
@pytest.mark.parametrize("span,expected",[(2,"unknown_incomplete"),(48,"no_recent_observed")])
async def test_empty_window_vs_short_stale_snapshot(tmp_path,monkeypatch,span,expected):
    monkeypatch.setenv("FAST_NEWS_PUBLISHER_CATALOG",str(tmp_path/"missing.json"))
    def handler(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(200,text="User-agent: *\nAllow: /")
        if req.url.path=="/":
            return httpx.Response(200,text='<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head></html>')
        if req.url.path=="/rss.xml":
            stamps=[NOW-timedelta(hours=h) for h in (25,25+span)]
            return httpx.Response(200,text="<rss><channel>"+ "".join(
                f"<item><link>{ROOT}news/{i}</link><pubDate>{stamp.strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate></item>"
                for i,stamp in enumerate(stamps))+"</channel></rss>")
        return httpx.Response(404)
    result=await NewsEngine(brain=BrainStore(tmp_path/"brain.sqlite3"),
        transport=httpx.MockTransport(handler)).scan(ROOT,hours=24,now=NOW,force_cold=True,no_learn=True)
    assert not result.report.confirmed
    assert result.report.observation_outcome==expected,(result.report.status,result.report.errors,result.report.window_supported)

@pytest.mark.parametrize("status",["resource_limit","pagination_incomplete","access_denied","site_learning_required"])
def test_incomplete_cannot_claim_quiet(status):
    report=DiscoveryReport(ROOT,NOW,24,status=status,incomplete=True,window_supported=True)
    assert report.observation_outcome=="unknown_incomplete"
    assert status in report.observation_reasons
    report.articles.append(Article(ROOT+"news/1",published_at=NOW,date_status=DateStatus.CONFIRMED))
    assert report.observation_outcome=="news_found"
