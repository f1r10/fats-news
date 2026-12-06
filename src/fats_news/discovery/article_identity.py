"""Reviewed publisher-specific article identity, not URL discovery.

Aawsat's short node URLs and Arabic section/ID-slug URLs were observed
in 23 matching title/publication-time pairs in the operator's live log.
Only the exact Arabic origin is covered. Never synthesize a fetch URL.
"""
from collections import defaultdict
from dataclasses import replace
from urllib.parse import urlsplit, unquote
import re

from fats_news.parsers.merge import merge_articles

ROOT = "https://aawsat.com/"
SHORT = re.compile(r"/node/([1-9]\d{5,11})")
LONG = re.compile(r"(?:/[^/]+){1,5}/([1-9]\d{5,11})-([^/]+)")
ARABIC = re.compile(r"[\u0600-\u06ff]")


def article_identity(url):
    """Stable comparison key; never used as a network request URL."""
    try:
        p=urlsplit(url)
        if (p.scheme!="https" or p.netloc!="aawsat.com" or p.query or p.fragment):
            return url
        path=unquote(p.path,errors="strict")
        # Encoded slashes, malformed paths and non-article leaves are not aliases.
        if "//" in path or "%2f" in p.path.lower() or "\\" in path:
            return url
        short=SHORT.fullmatch(path)
        if short:
            return ROOT+"node/"+short[1]
        long=LONG.fullmatch(path)
        if long and ARABIC.search(long[2]) and ARABIC.search(path.rsplit("/",1)[0]):
            return ROOT+"node/"+long[1]
    except (UnicodeError,ValueError,TypeError):
        pass
    return url


def identity_representatives(rows):
    """Choose only observed URLs; prefer the feed's stable short URL."""
    groups=defaultdict(set)
    for a in rows:
        groups[article_identity(a.url)].add(a.url)
    return {key: min(urls,key=lambda u:(u!=key,len(u),u)) for key,urls in groups.items()}


def merge_identity(rows,representatives=None):
    """Merge aliases before source scoring; retain conflicting date evidence."""
    rows=list(rows)
    representatives=representatives if representatives is not None else identity_representatives(rows)
    mapped=[]
    for article in rows:
        key=article_identity(article.url)
        url=representatives.get(key,article.url)
        if url!=article.url:
            metadata=dict(article.metadata)
            metadata.setdefault("observed_alias_url",article.url)
            metadata.setdefault("source_document",article.source or article.url)
            mapped.append(replace(article,url=url,metadata=metadata))
        else:
            mapped.append(article)
    return merge_articles(mapped)


def normalize_discovery(discovery,*,now,hours):
    """Apply one observed representative consistently to every source cohort."""
    from datetime import timedelta
    all_rows=list(discovery.articles)+[a for rows in discovery.source_articles.values() for a in rows]
    reps=identity_representatives(all_rows)
    rows={u:merge_identity(group,reps) for u,group in discovery.source_articles.items()}
    articles=merge_identity(discovery.articles,reps)
    cutoff=now-timedelta(hours=hours)
    observations=[]
    for obs in discovery.observations:
        if obs.url not in rows:
            observations.append(obs)
            continue
        group=rows[obs.url]
        dates=[a.published_at for a in group if a.published_at is not None]
        observations.append(replace(obs,articles_found=len(group),dated_articles=len(dates),
            recent_articles=sum(cutoff<=stamp<=now for stamp in dates),
            oldest_published_at=min(dates,default=None),newest_published_at=max(dates,default=None)))
    return replace(discovery,articles=articles,source_articles=rows,observations=observations)
