import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient, AccessDeniedBurst
from fats_news.core.cooldown_store import CooldownStore
from fats_news.discovery.homepage import AccessPolicy
from fats_news.discovery.sources import fetch_source
from fats_news.parsers.registry import ParserRegistry

ROOT = "https://example.com/"
NOW = datetime(2026, 12, 5, 14, tzinfo=timezone.utc)


def test_cooldown_persistent_and_never_shortened(tmp_path):
    path = tmp_path / "cooldowns.sqlite3"
    store = CooldownStore(path)
    assert store.remaining("example.com", now=100) == 0
    assert not path.exists()
    store.record("example.com", 60, now=100)
    CooldownStore(path).record("example.com", 5, now=110)
    assert CooldownStore(path).remaining("example.com", now=110) == 50
    assert CooldownStore(path).remaining("other.com", now=110) == 0
    assert CooldownStore(path).remaining("example.com", now=161) == 0


def test_cooldown_blocks_separate_process_without_network(tmp_path):
    state = tmp_path / "transport.sqlite3"
    env = dict(os.environ, FAST_NEWS_COOLDOWN_DB=str(state))
    subprocess.run(
        [sys.executable, "-c",
         "from fats_news.core.cooldown_store import CooldownStore, state_path; "
         "CooldownStore(state_path()).record('example.com', 60)"],
        env=env, check=True, capture_output=True, text=True,
    )
    probe = subprocess.run(
        [sys.executable, "-c",
         "import asyncio; "
         "from fats_news.core.client import HTTPClient, HostCooldown; "
         "\nasync def check():\n"
         " async with HTTPClient() as client:\n"
         "  try:\n"
         "   await client.get('https://example.com/news')\n"
         "  except HostCooldown:\n"
         "   print('blocked')\n"
         "\nasyncio.run(check())"],
        env=env, check=True, capture_output=True, text=True,
    )
    assert probe.stdout.strip() == "blocked"


@pytest.mark.asyncio
async def test_denial_storm_stops_queued_requests():
    seen = []
    async def handler(request):
        seen.append(str(request.url))
        return httpx.Response(403)
    async with HTTPClient(transport=httpx.MockTransport(handler), per_host_concurrency=1) as client:
        results = await asyncio.gather(*(client.get(ROOT+str(i)) for i in range(12)), return_exceptions=True)
        assert len(seen) == 3
        assert client.metrics.http_requests == 3
        assert client.denied_burst(ROOT)
        assert not client.challenge_blocked(ROOT)
        assert sum(isinstance(item, AccessDeniedBurst) for item in results) == 9


@pytest.mark.asyncio
async def test_single_denial_not_global():
    async def handler(request):
        return httpx.Response(403 if request.url.path == "/private" else 200)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        assert (await client.get(ROOT+"private")).status_code == 403
        assert (await client.get(ROOT+"news")).status_code == 200
        assert not client.access_blocked(ROOT)


@pytest.mark.asyncio
async def test_source_secure_redirect():
    seen=[]
    async def handler(request):
        seen.append(str(request.url))
        if request.url.path == "/sitemap.xml":
            return httpx.Response(301, headers={"location":"http://example.com/posts.xml"})
        return httpx.Response(200, text="<urlset/>")
    policy=AccessPolicy(root_url=ROOT,allowed=True)
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_source(client,ParserRegistry(),policy,ROOT+"sitemap.xml",checked_at=NOW,hours=24)
    assert seen == [ROOT+"sitemap.xml",ROOT+"posts.xml"]


@pytest.mark.asyncio
async def test_secure_redirect_obeys_guard():
    seen=[]
    async def handler(request):
        seen.append(str(request.url))
        return httpx.Response(301, headers={"location":"http://example.com/private.xml"})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await client.get(ROOT+"sitemap.xml",url_guard=lambda url: url==ROOT+"sitemap.xml",secure_source_redirect=True)
    assert seen == [ROOT+"sitemap.xml"]


@pytest.mark.asyncio
async def test_secure_redirect_does_not_allow_cross_host():
    seen=[]
    async def handler(request):
        seen.append(str(request.url))
        return httpx.Response(301, headers={"location":"http://other.com/feed.xml"})
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await client.get(ROOT+"sitemap.xml",url_guard=lambda url: url.startswith(ROOT),secure_source_redirect=True)
    assert seen == [ROOT+"sitemap.xml"]
