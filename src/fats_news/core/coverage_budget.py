"""Source scheduling hints only; never proof of publication time or completeness."""
import os
import re
from datetime import timedelta
from urllib.parse import urlsplit


def adaptive_cap(base, *, enabled):
    if not enabled or base < 12:
        return base
    cap = int(os.getenv("FAST_NEWS_ADAPTIVE_SOURCE_CAP", "0"))
    if not 0 <= cap <= 120:
        raise ValueError("Adaptive cap must be between 0 and 120")
    return max(base, cap)


def source_hints(url, *, root, now, hours, lastmod=None):
    path = urlsplit(url).path.lower()
    tokens = set(re.split(r"[^a-z0-9]+", path))
    leaf = path.rstrip("/").rsplit("/", 1)[-1]
    structured = ("sitemap" in path or leaf.endswith((".xml", ".xml.gz", ".rss", ".atom"))
                  or bool(tokens & {"rss", "atom", "feed", "feeds"}))
    if not structured:
        return -50, False
    cutoff = now - timedelta(hours=hours)
    dates = re.findall(r"(?<![0-9])((?:19|20)[0-9]{2})(?:[-_/]?([01][0-9]))?(?![0-9])", path)
    old = bool(dates) and all(int(y) < cutoff.year or (int(y) == cutoff.year and m and 1 <= int(m) <= 12 and int(m) < cutoff.month) for y, m in dates)
    fresh = lastmod is not None and cutoff <= lastmod <= now
    news = bool(tokens & {"news", "googlenews", "newssitemap", "newsmap", "latest", "breaking", "recent"})
    feed = bool(tokens & {"rss", "atom", "feed", "feeds"}) or leaf.endswith((".rss", ".atom"))
    ancillary = bool(tokens & {"author", "authors", "tag", "tags", "theme", "themes", "topic", "topics", "audio", "video", "videos", "image", "images", "comments", "category", "categories"})
    archive = bool(tokens & {"archive", "archives"})
    current_partition = any(int(y) == now.year and (not m or int(m) == now.month) for y, m in dates)
    bonus = 25 + 100 * news + 70 * feed + 25 * ("index" in tokens) + 30 * fresh
    bonus -= 70 * ancillary + 50 * archive + 100 * old
    if ancillary or (old and not fresh):
        return bonus, False
    # Root declarations, current partitions and explicit recent news/feed
    # children may justify extra probes. Never infer that skipped sources
    # have no unique news. The report remains provisional if queue remains.
    worthy = bool((root and not archive) or news or feed or fresh or current_partition)
    return bonus, worthy



def archive_partition(url):
    """Date-shaped XML archive paths are scheduling hints, not proof.

    Support year, month, reversed month/year, ISO week, named month and
    explicitly named numeric month/day query. Keep origin and path family.
    """
    from datetime import datetime, timezone
    from urllib.parse import parse_qs
    parsed = urlsplit(url)
    path = parsed.path.lower()
    if not path.endswith((".xml", ".xml.gz")):
        return None
    year_pat = r"(?:19|20)[0-9]{2}"
    month_pat = r"(?:0[1-9]|1[0-2])"
    names = {name: i for i, name in enumerate("january february march april may june july august september october november december".split(), 1)}
    pattern = (rf"(?<![0-9a-z])(?P<weekyear>{year_pat})w(?P<week>0[1-9]|[1-4][0-9]|5[0-3])(?![0-9])"
        rf"|(?<![0-9a-z])(?P<revmonth>{month_pat})[./_-](?P<revyear>{year_pat})(?![0-9])"
        rf"|(?<![0-9a-z])(?P<year>{year_pat})(?:[-_./]?(?P<month>{month_pat})|[-_./](?P<name>{'|'.join(names)}))?(?![0-9a-z])")
    matches = list(re.finditer(pattern, path))
    if len(matches) != 1:
        return None
    m = matches[0]
    try:
        if m['weekyear']:
            start = datetime.fromisocalendar(int(m['weekyear']), int(m['week']), 1).replace(tzinfo=timezone.utc)
            end = start + timedelta(days=7)
            granularity = 'week'
        else:
            year = int(m['year'] or m['revyear'])
            month = int(m['month'] or m['revmonth'] or names.get(m['name'], 0))
            if not month and re.match(r"[-_/][0-9]{2}(?![0-9])", path[m.end():]):
                return None
            if parsed.query:
                q = parse_qs(parsed.query, strict_parsing=True)
                if month or set(q) != {'m','d'} or any(len(v)!=1 for v in q.values()):
                    return None
                start = datetime(year,int(q['m'][0]),int(q['d'][0]),tzinfo=timezone.utc)
                end = start + timedelta(days=1)
                granularity = 'day'
            else:
                start = datetime(year,month or 1,1,tzinfo=timezone.utc)
                end = datetime(year+1,1,1,tzinfo=timezone.utc) if not month or month==12 else datetime(year,month+1,1,tzinfo=timezone.utc)
                granularity = 'month' if month else 'year'
    except (ValueError, TypeError, OverflowError):
        return None
    if parsed.query and granularity != 'day':
        return None
    family = (parsed.scheme, parsed.netloc, path[:m.start()], path[m.end():], granularity)
    return family, start, end


def live_sitemap_family(url):
    """Only explicitly live-looking, non-partitioned section map families.

    This is a bounded scheduling hint, not a claim of temporal coverage.
    Require observed successful siblings under the same advertised index.
    """
    parsed = urlsplit(url)
    directory, _, leaf = parsed.path.rpartition('/')
    if parsed.query or archive_partition(url):
        return None
    match = re.fullmatch(r"(?:[a-z0-9_-]+[-_])?(sitemap[-_](?:new|news|latest|recent|today)\.xml(?:\.gz)?)", leaf, re.I)
    if not match:
        return None
    return parsed.scheme, parsed.netloc, directory, match[1].lower()
