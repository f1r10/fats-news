import json
from datetime import datetime, timezone

import httpx
import pytest

from fats_news.core.client import HTTPClient
from fats_news.core.models import SourceKind
from fats_news.discovery.homepage import discover_homepage
from fats_news.discovery.sources import discover_sources
from fats_news.parsers.registry import ParserRegistry, UnsupportedDocument

ROOT = 'https://publisher.test/'
API = ROOT + 'latest.json'
NOW = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)


def records():
    return [{'typeAttributes': {'url': f'/news/{i}'}, 'publishedAt': 1796493600000 + i * 1000,
             'title': f'News {i}'} for i in range(3)]


def parse(data):
    return ParserRegistry().parse(json.dumps(data).encode(), API, allow_custom_json=True)


def test_nested_list_mapping_and_signature():
    doc = parse({'response': {'collection': records()}})
    assert doc.kind == SourceKind.JSON_API and doc.parser_id == 'inferred_json_list'
    assert len(doc.articles) == 3
    assert doc.articles[0].published_at == datetime.fromtimestamp(1796493600, tz=timezone.utc)
    changed = records()
    changed[0]['title'] = 'Fresh title'
    assert parse({'response': {'collection': changed}}).structure_signature == doc.structure_signature
    assert parse(changed).structure_signature != doc.structure_signature


@pytest.mark.parametrize('unit,value', [('seconds',1796493600), ('text','2026-12-05T18:00:00Z')])
def test_explicit_publication_formats(unit,value):
    rows = records()
    for r in rows:r['publishedAt'] = value
    assert all(a.published_at == datetime.fromtimestamp(1796493600,tz=timezone.utc) for a in parse(rows).articles)


@pytest.mark.parametrize('change', ['updated','naive','external','bool','duplicate','mixed','ambiguous_date','ambiguous_title','self','missing','small','multiple','versioned'])
def test_refuses_ambiguous_or_untrusted_collection(change):
    rows = records()
    data = rows
    if change == 'updated':
        for r in rows:r['updatedAt']=r.pop('publishedAt')
    elif change == 'naive': rows[0]['publishedAt']='2026-12-05T18:00:00'
    elif change == 'external': rows[0]['typeAttributes']['url']='https://evil.test/news/1'
    elif change == 'bool': rows[0]['publishedAt']=True
    elif change == 'duplicate': rows=[rows[0]]*3;data=rows
    elif change == 'mixed': rows[0]['publishedAt']=1796493600
    elif change == 'ambiguous_date':
        for r in rows:r['datePublished']='2026-12-05T17:00:00Z'
    elif change == 'ambiguous_title':
        for r in rows:r['headline']='Different headline'
    elif change == 'self': rows[0]['typeAttributes']['url']=API
    elif change == 'missing': del rows[0]['title']
    elif change == 'small':data=rows[:2]
    elif change == 'multiple':data={'one':rows,'two':rows}
    elif change == 'versioned':data={'version':'unknown','items':rows}
    with pytest.raises(UnsupportedDocument):parse(data)


def test_registry_does_not_infer_when_not_enabled():
    with pytest.raises(UnsupportedDocument):ParserRegistry().parse(json.dumps(records()).encode(),API)


@pytest.mark.asyncio
async def test_declared_json_source_discovery_without_article_requests():
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if req.url.path=='/robots.txt':return httpx.Response(200,text='User-agent: *\nDisallow: /private/\n')
        if req.url.path=='/':return httpx.Response(200,text='''<html><head>
            <link rel="alternate" type="application/json" href="/latest.json">
            <link rel="alternate" type="application/json" href="/private/hidden.json">
            <link rel="alternate" type="application/json" href="https://other.test/latest.json">
            </head></html>''')
        if str(req.url)==API:return httpx.Response(200,json=records())
        pytest.fail('Unexpected request: '+str(req.url))
    async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
        home=await discover_homepage(client,ROOT)
        assert home.feed_urls == [API]
        assert 'https://other.test/latest.json' in home.policy.external_source_hints
        discovered=await discover_sources(client,home.candidate_urls,home.policy,hours=24,now=NOW)
    assert calls == [ROOT+'robots.txt',ROOT,API]
    assert len(discovered.articles)==3
    assert discovered.observations[0].parser_id=='inferred_json_list'
    assert any('coverage is provisional' in e for e in discovered.errors)
