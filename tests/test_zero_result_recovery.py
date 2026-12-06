"""Regression fixtures derived from publisher display formats, not live calls."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from zipfile import ZipFile

import pytest

from fats_news.parsers.dates import parse_publication_date
from fats_news.parsers.article import parse_article_html
from tools.build_publisher_catalog import CatalogBuilder


@pytest.mark.parametrize('raw, expected', [
    ('06-12-2026 06:45', datetime(2026, 12, 6, 3, 45, tzinfo=timezone.utc)),
    ('12:41:00 06 -01- 2026', datetime(2026, 1, 6, 9, 41, tzinfo=timezone.utc)),
    ('السبت - pm 03:01 | 2026-12-05', datetime(2026, 12, 5, 12, 1, tzinfo=timezone.utc)),
    ('02:07 م 04/08/2026', datetime(2026, 8, 4, 11, 7, tzinfo=timezone.utc)),
    ('١٢:٠٠ ص ٠٦/١٢/٢٠٢٦', datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)),
])
def test_full_local_publisher_formats(raw, expected):
    assert parse_publication_date(raw) is None
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Amman')) == expected


@pytest.mark.parametrize('raw', ['منذ 4 ساعات', '06-12-2026', 'pm 13:01 | 2026-12-05',
                                '02:07 م 31/02/2026', '02:07 م 04/08'])
def test_ambiguous_or_invalid_dates_stay_unknown(raw):
    assert parse_publication_date(raw, default_timezone=ZoneInfo('Asia/Amman')) is None


@pytest.mark.parametrize('host, label, expected', [
    ('alanbatnews.net', 'تاريخ النشر : السبت - pm 03:01 | 2026-12-05',
     datetime(2026, 12, 5, 12, 1, tzinfo=timezone.utc)),
    ('almamlakatv.com', 'تاريخ الإنشاء: 06-12-2026 06:45',
     datetime(2026, 12, 6, 3, 45, tzinfo=timezone.utc)),
    ('other.example', 'تاريخ الإنشاء: 06-12-2026 06:45', None),
])
def test_article_header_publication_labels(monkeypatch, host, label, expected):
    monkeypatch.setenv('FAST_NEWS_SITE_TIMEZONES', json.dumps({host: 'Asia/Amman'}))
    body = ('<html><head><meta property="og:type" content="article"></head>'
            '<body><header><h1>A publisher article</h1><span>' + label + '</span>'
            '<span class="updated"><time datetime="2026-12-06T15:00:00Z">Update</time></span>'
            '</header></body></html>').encode()
    assert parse_article_html(body, 'https://' + host + '/article/1').published_at == expected


def test_reviewed_listing_precedes_currency(tmp_path):
    p = tmp_path / 'archive.zip'
    root = 'https://www.masrawy.com/'
    with ZipFile(p, 'w') as archive:
        archive.writestr('profiles/site.json', json.dumps({'base_url': root,
            'strategies': {'new': [{'type': 'listing_poll', 'urls': [root, root+'currency',
                root+'currency?currency=usd', root+'currency?currency=eur', root+'today']} ]}}))
    builder = CatalogBuilder()
    builder.news_gatherer(p)
    entry = builder.build(1)['sites'][root]
    assert entry['listing_sources'][:2] == [root+'Today', root+'channel/news']
    assert 'reviewed-public-listing' in entry['provenance']


def test_html_decoder_respects_declared_legacy_encoding():
    from fats_news.parsers.html_dom import html_document
    markup = '<html><head><meta charset="windows-1251"></head><body><h1>Новости</h1></body></html>'
    assert html_document(markup.encode('cp1251')).xpath('//h1')[0].text == 'Новости'
