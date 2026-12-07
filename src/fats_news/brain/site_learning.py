"""Explicit discovery/training and fixed-plan replay, separate from ordinary Brain.

The training database contains source strategies and aggregate evidence only.
An observed reference is not proof of complete publisher coverage.
"""
import argparse
import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit, parse_qsl

from fats_news.brain.compiler import compile_strategy
from fats_news.brain.models import PlanRole
from fats_news.brain.coverage import audit_coverage, validate_execution
from fats_news.brain.patterns import learn_url_patterns
from fats_news.brain.planner import ExecutionPlan
from fats_news.brain.store import DEFAULT_DB_PATH, site_key, encode_profile, decode_profile
from fats_news.brain.temporal import live_horizon_supports, learned_horizon_supports, horizon_supports
from fats_news.core.client import HTTPClient, ScanResourceLimit
from fats_news.core.coverage_budget import archive_partition
from fats_news.core.models import DiscoveryReport, ScanMetrics, ScanMode, SourceKind
from fats_news.core.publication_context import (
    bind_publication, isolated_publication_scan, select_publication_settings,
)
from fats_news.discovery.canonical import canonical_redirect_allowed
from fats_news.discovery.federation import configured_external_roots, authorize_external_sources
from fats_news.discovery.homepage import discover_homepage, discover_robots, USER_AGENT
from fats_news.discovery.publisher_catalog import catalog_sources
from fats_news.discovery.sources import SourceDiscovery, discover_sources, sitemap_sample_family
from fats_news.engine import EngineResult, combine_discoveries
from fats_news.parsers.dates import classify_articles, parse_publication_date
from fats_news.parsers.merge import merge_articles
from fats_news.discovery.article_identity import article_identity, normalize_discovery
from fats_news.discovery.metadata_cache import MetadataCache, metadata_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS studies (
    origin TEXT PRIMARY KEY, checked_at TEXT NOT NULL, evidence_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learned_plans (
    origin TEXT NOT NULL, hours INTEGER NOT NULL,
    checked_at TEXT NOT NULL, profile_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
    PRIMARY KEY (origin,hours)
);
CREATE TABLE IF NOT EXISTS partial_plans (
    origin TEXT NOT NULL, hours INTEGER NOT NULL,
    checked_at TEXT NOT NULL, profile_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
    PRIMARY KEY (origin,hours)
);
"""
REPLAY_LIMITS = dict(max_requests=80, max_total_bytes=32*1024*1024,
                     max_elapsed_seconds=45, max_source_documents=40)
TRAIN_LIMITS = dict(max_requests=240, max_total_bytes=100*1024*1024,
                    max_elapsed_seconds=180, max_source_documents=120)
DEEP_TRAIN_LIMITS = dict(max_requests=480,max_total_bytes=160*1024*1024,
                         max_elapsed_seconds=300,max_source_documents=160)


def learning_path():
    explicit = os.getenv("FAST_NEWS_SITE_LEARN_DB")
    brain = Path(os.getenv("FAST_NEWS_BRAIN_DB") or DEFAULT_DB_PATH).expanduser().resolve()
    path = Path(explicit).expanduser().resolve() if explicit else brain.with_name(brain.stem+".site-learn.sqlite3")
    if path == brain:
        raise ValueError("Site-learning database must be separate from ordinary Brain")
    return path


class PacingState:
    """Shared pacing across the reference and independent learning replays."""
    def __init__(self, min_delay=0.0):
        self.min_delay = min_delay
        self.delays = {}
        self.last = {}
        self.locks = {}


class SiteLearningClient(HTTPClient):
    def __init__(self, *, pacing=None, **kwargs):
        super().__init__(**kwargs)
        self.pacing = pacing if pacing is not None else PacingState()

    async def _request_once(self, url):
        from urllib.robotparser import RobotFileParser
        key = url.host.lower().removeprefix('www.')
        state = self.pacing
        async def send():
            try:
                response = await super(SiteLearningClient, self)._request_once(url)
            finally:
                state.last[key] = time.monotonic()
            if url.path == "/robots.txt" and response.status_code == 200:
                text = response.content.decode("utf-8-sig",errors="replace")
                if not text.lstrip().startswith("<"):
                    robots = RobotFileParser()
                    robots.parse(text.splitlines())
                    rate = robots.request_rate(USER_AGENT)
                    delay = max(float(robots.crawl_delay(USER_AGENT) or 0),
                                rate.seconds/rate.requests if rate and rate.requests>0 else 0)
                    # Preserve a more conservative known delay for this
                    # training session even if a later document changes it.
                    state.delays[key] = max(delay,state.delays.get(key,0))
            return response
        delay = max(state.min_delay,state.delays.get(key,0))
        if not delay:
            return await send()
        lock = state.locks.setdefault(key,asyncio.Lock())
        async with lock:
            delay = max(state.min_delay,state.delays.get(key,0))
            wait = max(0,delay-(time.monotonic()-state.last.get(key,0)))
            if wait >= self.deadline-time.monotonic():
                self.resource_limited = True
                raise ScanResourceLimit("Publisher crawl delay exceeds remaining learning budget")
            if wait:
                await asyncio.sleep(wait)
            return await send()


def target_origin(value):
    if "://" not in value:
        value = "https://" + value
    p = urlsplit(value)
    if p.path not in ("","/") or p.query or p.fragment:
        raise ValueError("Site learning currently supports whole origins only")
    return site_key(value)


def clock(now):
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError("Learning clock must be timezone aware")
    return now.astimezone(timezone.utc)


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    db = sqlite3.connect(path,timeout=15)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        db.commit()
        return db
    except Exception:
        db.close()
        raise


def lookup_plan(target,hours,path=None):
    """No database creation on an ordinary scan of an unlearned site."""
    path = Path(path or learning_path()).resolve()
    if not path.is_file():
        return None, None
    try:
        origin = target_origin(target)
    except ValueError:
        return None, None
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        row = db.execute("SELECT hours,profile_json,evidence_json FROM learned_plans WHERE origin=? AND hours>=? ORDER BY hours LIMIT 1",(origin,hours)).fetchone()
        study = db.execute("SELECT evidence_json FROM studies WHERE origin=?",(origin,)).fetchone()
    if row:
        profile = decode_profile(row[1],0)
        if profile.learned_window_hours != row[0] or not canonical_redirect_allowed(origin,profile.site_url):
            raise ValueError("Learned plan identity or window mismatch")
        return (profile,json.loads(row[2])), json.loads(study[0]) if study else None
    return None,json.loads(study[0]) if study else None


def lookup_partial_plan(target,hours,path=None):
    """A separate, explicitly opted-in incomplete route, never an active plan."""
    path=Path(path or learning_path()).resolve()
    if not path.is_file():
        return None
    try:
        origin=target_origin(target)
    except ValueError:
        return None
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='partial_plans'").fetchone():
            return None
        row=db.execute("SELECT hours,profile_json,evidence_json FROM partial_plans WHERE origin=? AND hours>=? ORDER BY hours LIMIT 1",(origin,hours)).fetchone()
    if row is None:
        return None
    profile=decode_profile(row[1],0)
    proof=json.loads(row[2])
    if (profile.learned_window_hours!=row[0] or not canonical_redirect_allowed(origin,profile.site_url)
            or proof.get("status")!="partial_saved" or not replayable_profile(profile)):
        raise ValueError("Invalid partial plan")
    return profile,proof


def persist_study(path,origin,now,evidence,plans,partial=(),*,revoke_partial_windows=()):
    """Replace only successfully revalidated window plans, atomically.

    A failed study never erases a previous working plan. The latest study
    remains inspectable independently of the active plan.
    """
    with closing(connect(path)) as db, db:
        # Serialize the timestamp check and all plan writes across processes.
        db.execute("BEGIN IMMEDIATE")
        # A slower concurrent study must not overwrite newer evidence.
        previous=db.execute("SELECT checked_at FROM studies WHERE origin=?",(origin,)).fetchone()
        if previous and previous[0]>now.isoformat():
            return
        db.execute("INSERT OR REPLACE INTO studies VALUES (?,?,?)",
                   (origin,now.isoformat(),json.dumps(evidence,allow_nan=False)))
        for hours,profile,proof in plans:
            db.execute("INSERT OR REPLACE INTO learned_plans VALUES (?,?,?,?,?)",
                       (origin,hours,now.isoformat(),encode_profile(profile),json.dumps(proof,allow_nan=False)))
        # Keep the last usable partial strategy on transient failure.
        # Live replay still checks current robots, access and configuration.
        # Only a successful upgrade or explicit strict retraining revokes it.
        for hours in set(revoke_partial_windows)|{h for h,_,_ in plans}:
            db.execute("DELETE FROM partial_plans WHERE origin=? AND hours=?",(origin,hours))
        for hours,profile,proof in partial:
            db.execute("INSERT OR REPLACE INTO partial_plans VALUES (?,?,?,?,?)",
                       (origin,hours,now.isoformat(),encode_profile(profile),json.dumps(proof,allow_nan=False)))


def blocked(client,policy):
    return (not policy.allowed or policy.federation_failed
            or client.access_denial_seen or client.access_blocked(policy.root_url)
            or client.rate_limited(policy.root_url) or client.server_failure_seen)


def planned_sources(profile):
    return (*profile.primary_sources,*(s for s in profile.fallback_sources
                    if "publication:corroboration" in s.coverage_groups))


def stable_root(url):
    p = urlsplit(url)
    return not (archive_partition(url) is not None
                or sitemap_sample_family(url) is not None
                or re.search(r"/(?:19|20)\d{2}/\d{1,2}(?:/\d{1,2})?(?:/|$)",p.path)
                or re.search(r"/(?:page|pages|archive)/\d+(?:/|$)",p.path,re.I)
                or any(k.lower() in {"date","day","month","year","pageindex","pagenumber","page","offset"}
                       for k,_ in parse_qsl(p.query)))


def static_primary(profile):
    """Never freeze a moving pagination cursor as a reusable root."""
    return bool(profile.primary_sources) and all(stable_root(s.url) for s in planned_sources(profile))


def archive_family(url):
    part=archive_partition(url)
    if part:
        return ("dated",part[0])
    sample=sitemap_sample_family(url)
    if sample and sample[-1]=="numbered":
        return ("numbered",sample)
    return None


def archive_parent(profile,source):
    """Only an observed news-sitemap child of a stable index."""
    if not archive_family(source.url) or source.kind!=SourceKind.NEWS_SITEMAP or source.relation!="sitemap_child":
        return None
    parent=next((p for p in profile.inventory_sources if p.url==source.parent_url
                 and p.kind==SourceKind.SITEMAP_INDEX and stable_root(p.url)),None)
    if parent and urlsplit(parent.url).netloc==urlsplit(source.url).netloc and urlsplit(parent.url).scheme==urlsplit(source.url).scheme:
        return parent
    return None


def replayable_profile(profile):
    return bool(profile.primary_sources) and all(stable_root(s.url) or archive_parent(profile,s)
                                                  for s in planned_sources(profile))


async def resolve_archives(profile,client,policy,hours,now):
    """Resolve moving archive roots from a fresh, explicitly advertised index.

    Date partitions select requests only; article publication timestamps
    still come from news metadata. No synthesized URLs or frozen cursors.
    """
    from fats_news.discovery.sources import fetch_source
    from fats_news.parsers.registry import ParserRegistry
    cutoff=now-timedelta(hours=hours)
    indexes={}
    replacements={}
    groups={}
    diagnostics=[]
    for source in planned_sources(profile):
        if stable_root(source.url):
            continue
        parent=archive_parent(profile,source)
        if parent is None or not policy.source_permits(parent.url):
            raise ValueError("Archive parent unavailable or not permitted")
        if parent.url not in indexes:
            if client.reserve_sources(1)==0:
                raise ValueError("Archive index source budget exhausted")
            fetched=await fetch_source(client,ParserRegistry(),policy,parent.url,checked_at=now,hours=hours)
            client.metrics.discovered_sources+=1
            client.metrics.executed_sources+=1
            if not fetched.observation.success or fetched.document is None or fetched.document.kind!=SourceKind.SITEMAP_INDEX:
                raise ValueError("Archive index failed: "+str(fetched.observation.error))
            indexes[parent.url]=fetched.document
        family=archive_family(source.url)
        members=[]
        for url in indexes[parent.url].links:
            part=archive_partition(url)
            # Small numbered families are read in full, not sampled based
            # on an assumed ordering or on sitemap lastmod.
            if archive_family(url)==family and (family[0]=="numbered" or (part and part[1]<=now and part[2]>cutoff)):
                if not policy.source_permits(url):
                    raise ValueError("Current archive partition not permitted")
                members.append(url)
        members=sorted(set(members))
        if not members or len(members)>12:
            raise ValueError("No bounded current advertised archive family")
        replacements[source.url]=tuple(replace(source,url=u) for u in members)
        if source.role==PlanRole.PRIMARY:
            groups.setdefault((parent.url,family),set()).update(members)
        diagnostics.append({"learned":source.url,"index":parent.url,"current":members})
    selected={}
    for source in profile.sources:
        for item in replacements.get(source.url,(source,)):
            old=selected.get(item.url)
            if old is None or item.role==PlanRole.PRIMARY:
                selected[item.url]=item
    return replace(profile,sources=tuple(selected.values())),list(groups.values()),diagnostics


def archive_live_horizon(profile,discovery,groups,now,hours):
    if not groups:
        return live_horizon_supports(profile,discovery,checked_at=now,hours=hours)
    if discovery.truncated:
        return False
    # Each dated family is a single temporal route; checking each monthly
    # partition independently would reject legitimate boundary crossings.
    members=set().union(*groups)
    stable=tuple(s for s in profile.primary_sources if s.url not in members)
    if stable and not live_horizon_supports(replace(profile,sources=stable),discovery,checked_at=now,hours=hours):
        return False
    obs={o.url:o for o in discovery.observations}
    cutoff=now-timedelta(hours=hours)
    for group in groups:
        if any(u not in obs or not obs[u].success for u in group):
            return False
        dates=[a.published_at for u in group for a in discovery.source_articles.get(u,())
               if a.published_at is not None and a.published_at<=now]
        if not dates or not any(t>=cutoff for t in dates) or not horizon_supports((now-min(dates)).total_seconds()/3600,hours):
            return False
    return True


STRUCTURED = {SourceKind.RSS,SourceKind.ATOM,SourceKind.NEWS_SITEMAP,SourceKind.JSON_API}


def structured_boundary(discovery,hours,now):
    cutoff=now-timedelta(hours=hours)
    return any(o.success and o.kind in STRUCTURED and o.articles_found>0
        and o.articles_found==o.dated_articles and o.recent_articles>0
        and o.oldest_published_at is not None and o.oldest_published_at<=cutoff
        for o in discovery.observations)


def choose_profile(root,reference,hours,now,metrics,zone,calendar):
    """Select the least expensive observed route, not all redundant listings.

    A structured-only proposal must retain the observed URL/date evidence.
    All remaining observed sources stay in the inventory; no new permission.
    """
    def compile(d):
        return compile_strategy(root,d,checked_at=now,hours=hours,duration_ms=metrics.duration_ms,
                                retain_redundant_html=False)
    full=compile(reference)
    baseline=confirmed_map(reference,hours,now)
    # A structured-only proposal uses actual per-source evidence, not
    # the result of fetching the whole reference again.
    # A tiny fresh feed can tie a longer feed on hourly URL count but
    # cannot establish the requested time boundary. Filter by the actual
    # learned root horizon before ranking, keeping pagination members.
    families={}
    for source in full.sources:
        parent=archive_parent(full,source)
        if parent:
            families.setdefault((parent.url,archive_family(source.url)),[]).append(source)
    family_urls={source.url for members in families.values()
                 if len(members)<=12 and any(horizon_supports(p.observed_window_hours,hours) for p in members)
                 for source in members}
    urls={s.url for s in full.sources if s.kind in STRUCTURED
          and ((stable_root(s.url) and horizon_supports(s.observed_window_hours,hours)) or s.url in family_urls)}
    aliases={o.final_url:o.url for o in reference.observations if o.final_url}
    for _ in range(len(reference.observations)):
        added={aliases.get(e.child_url,e.child_url) for e in reference.edges
               if e.relation=="pagination" and aliases.get(e.parent_url,e.parent_url) in urls}
        if added<=urls:
            break
        urls.update(added)
    observations=[o for o in reference.observations if o.url in urls and o.kind in STRUCTURED and o.success]
    urls={o.url for o in observations}
    rows={u:reference.source_articles.get(u,[]) for u in urls}
    # Retain observed inventory parents in the temporary compile graph.
    parent_urls={parent for (parent,family),members in families.items() if any(p.url in urls for p in members)}
    observations+= [o for o in reference.observations if o.url in parent_urls and o.success]
    cheap=replace(reference,observations=observations,source_articles=rows,
                  articles=[a for group in rows.values() for a in group],publication_resolved_articles=None)
    observed=confirmed_map(cheap,hours,now)
    matching=sum(observed.get(u)==stamp for u,stamp in baseline.items())
    # Never omit an observed conflicting date or a required corroborator.
    no_conflicts=not window_conflicts(reference,hours,now)
    selected=full
    if (baseline and matching/len(baseline)>=.99 and all(baseline.get(u)==stamp for u,stamp in observed.items())
            and no_conflicts):
        candidate=compile(cheap)
        if replayable_profile(candidate) and all(
                horizon_supports(p.observed_window_hours,hours) if stable_root(p.url) else p.url in family_urls
                for p in candidate.primary_sources):
            keys={s.url for s in candidate.sources}
            alternatives=tuple(replace(s,role=PlanRole.FALLBACK) if s.role==PlanRole.PRIMARY else s
                               for s in full.sources if s.url not in keys)
            selected=replace(candidate,sources=candidate.sources+alternatives)
            if not any(relevant_conflict(a,hours,now) for a in merge_articles(reference.articles)):
                # All selected dates match; old contradictions do not require
                # fetching a whole HTML source in a narrower window.
                selected=replace(selected,sources=tuple(replace(p,coverage_groups=tuple(
                    g for g in p.coverage_groups if g!="publication:corroboration")) for p in selected.sources))
    return replace(selected,publication_timezone=zone,publication_calendar=calendar)


def replay_key(profile):
    return tuple((s.url,s.kind,s.parser_id,s.parser_version,s.structure_signature)
                 for s in planned_sources(profile))


def alternate_profiles(profile,reference,hours,now):
    """Generate bounded substitutes from observed source cohorts only.

    Each alternative must match the reference dates, meet the same recall
    floor and establish a historical horizon. A failed source is never
    blindly replaced by an unobserved endpoint.
    """
    baseline=confirmed_map(reference,hours,now)
    if not baseline or window_conflicts(reference,hours,now):
        return
    by_url={o.url:o for o in reference.observations}
    aliases={o.final_url:o.url for o in reference.observations if o.final_url}
    edges={}
    for e in reference.edges:
        if e.relation=="pagination":
            edges.setdefault(aliases.get(e.parent_url,e.parent_url),set()).add(aliases.get(e.child_url,e.child_url))
    eligible=[]
    for source in profile.sources:
        if (source.role not in (PlanRole.PRIMARY,PlanRole.FALLBACK)
                or not stable_root(source.url)
                or not horizon_supports(source.observed_window_hours,hours)
                or source.date_quality<.9):
            continue
        members=set()
        pending=[source.url]
        while pending:
            u=pending.pop()
            if u in members:
                continue
            members.add(u)
            pending.extend(edges.get(u,()))
        if any(u not in by_url or not by_url[u].success for u in members):
            continue
        subset=SourceDiscovery(articles=[a for u in members for a in reference.source_articles.get(u,())])
        dates=confirmed_map(subset,hours,now)
        if dates and all(baseline.get(u)==stamp for u,stamp in dates.items()):
            eligible.append((source,dates))
    # Independent source paths, then replacements for an original root.
    # Only a few proposals are needed; never search the powerset of a site.
    eligible.sort(key=lambda pair:(pair[0].kind not in STRUCTURED,pair[0].mean_latency_ms,pair[0].url))
    primary={s.url for s in profile.primary_sources}
    alternatives=[]
    seen={replay_key(profile)}
    def propose(selected):
        keys={s.url for s in selected}
        dates={u:stamp for s,rows in eligible if s.url in keys for u,stamp in rows.items()}
        if len(dates)/len(baseline)<.99:
            return
        # Preserve any source explicitly needed to corroborate dates.
        sources=tuple(replace(s,role=PlanRole.PRIMARY if s.url in keys else PlanRole.FALLBACK)
                      if s.role in (PlanRole.PRIMARY,PlanRole.FALLBACK) else s for s in profile.sources)
        candidate=replace(profile,sources=sources)
        key=replay_key(candidate)
        if key not in seen and static_primary(candidate) and learned_horizon_supports(candidate,hours):
            seen.add(key)
            alternatives.append(candidate)
    for source,dates in eligible:
        if len(dates)/len(baseline)>=.99:
            propose([source])
            if len(alternatives)>=3:
                return alternatives
    for excluded in sorted(primary)[:6]:
        selected=[]
        covered=set()
        remaining=[(s,rows) for s,rows in eligible if s.url!=excluded]
        while remaining and len(covered)/len(baseline)<.99:
            remaining.sort(key=lambda pair:(-len(pair[1].keys()-covered)/max(pair[0].mean_latency_ms,1),
                                            pair[0].kind not in STRUCTURED,pair[0].url))
            source,rows=remaining.pop(0)
            if not rows.keys()-covered:
                break
            selected.append(source)
            covered.update(rows)
        propose(selected)
        if len(alternatives)>=3:
            break
    return alternatives


def result_articles(discovery,hours,now):
    rows=discovery.publication_resolved_articles
    return classify_articles(rows if rows is not None else merge_articles(discovery.articles),hours=hours,now=now)


def relevant_conflict(article,hours,now):
    if not article.metadata.get("publication_conflict"):
        return False
    dates={stamp for raw in article.metadata.get("publication_candidates",())
           if (stamp:=parse_publication_date(raw)) is not None}
    dates.update(stamp for entry in article.metadata.get("publication_evidence",())
                 if isinstance(entry,dict) and (stamp:=parse_publication_date(entry.get("value"))) is not None)
    # Unknown conflict ranges remain relevant; known outside-window
    # contradictions stay UNKNOWN_DATE but do not block this window.
    return not dates or any(now-timedelta(hours=hours)<=stamp<=now for stamp in dates)


def window_conflicts(discovery,hours,now):
    return [a for a in result_articles(discovery,hours,now) if relevant_conflict(a,hours,now)]


def conflict_diagnostics(discovery,hours,now):
    """Aggregate evidence signatures only; no historical article URLs."""
    from collections import Counter
    observed={o.url for o in discovery.observations}
    observed.update(o.final_url for o in discovery.observations if o.final_url)
    fields=Counter()
    sources=Counter()
    offsets=Counter()
    micros=Counter()
    pairs=Counter()
    for article in window_conflicts(discovery,hours,now):
        entries=[e for e in article.metadata.get("publication_evidence",()) if isinstance(e,dict)]
        labels=set()
        origins=set()
        for e in entries:
            field=e.get("field")
            labels.add(field[:100] if isinstance(field,str) and field else "unknown_field")
            doc=e.get("source_document")
            origins.add("article_page" if doc==article.url else doc if isinstance(doc,str) and doc in observed else "other_or_unknown")
        fields.update(labels or {"unknown_field"})
        sources.update(origins or {"other_or_unknown"})
        dates=sorted({p for raw in article.metadata.get("publication_candidates",())
                      if (p:=parse_publication_date(raw)) is not None})
        if len(dates)>1:
            offsets.update({int((dates[i]-dates[i-1]).total_seconds()) for i in range(1,len(dates))})
            micros.update({(dates[i]-dates[i-1])//timedelta(microseconds=1) for i in range(1,len(dates))})
        # Pair evidence by field, preserving signed offset and subsecond
        # precision. Bound input even for malformed publisher metadata.
        field_stamps=sorted({(e["field"][:100],stamp) for e in entries[:32]
                             if isinstance(e.get("field"),str) and (stamp:=parse_publication_date(e.get("value"))) is not None})
        pairs.update({(left,right,(b-a)//timedelta(microseconds=1))
                      for i,(left,a) in enumerate(field_stamps)
                      for right,b in field_stamps[i+1:] if left!=right})
    return {"fields":dict(fields.most_common(12)),"sources":dict(sources.most_common(12)),
            "timestamp_difference_seconds":{str(k):v for k,v in offsets.most_common(12)},
            "timestamp_difference_microseconds":{str(k):v for k,v in micros.most_common(12)},
            "field_pair_offsets":[{"from":left,"to":right,"difference_microseconds":delta,"articles":count}
                                  for (left,right,delta),count in pairs.most_common(24)]}


async def corroborate(discovery,client,policy,profile,hours,now,*,deep=False):
    from fats_news.discovery.articles import resolve_publication_conflicts
    rows=merge_articles(discovery.articles)
    if not any(relevant_conflict(a,hours,now) for a in rows):
        return
    # Existing resolver requires an independently fetched article page
    # with a single explicit timestamp equal to one observed candidate.
    checks=48 if deep else 16
    resolved,errors=await resolve_publication_conflicts(client,policy,profile,rows,checked_at=now,hours=hours,
        extra_budget=checks,max_checks=checks)
    discovery.publication_resolved_articles=resolved
    discovery.errors.extend(errors)


def date_diagnostics(discovery):
    """Bounded raw date examples, not article contents or URL histories."""
    from collections import Counter
    output=[]
    for observation in discovery.observations:
        rows=discovery.source_articles.get(observation.url,())
        missing=[a for a in rows if a.published_at is None and not a.metadata.get("publication_conflict")]
        if not missing:
            continue
        examples=[]
        fields=Counter()
        for a in missing:
            field=a.metadata.get("publication_field") or a.discovery_method or "unknown"
            fields[str(field)[:100]]+=1
            raw=a.metadata.get("publication_raw") or a.metadata.get("feed_date_raw") or []
            if isinstance(raw,str):
                raw=[raw]
            for value in raw if isinstance(raw,(list,tuple)) else ():
                if isinstance(value,str) and len(value)<=160 and value not in examples and len(examples)<5:
                    examples.append(value)
        output.append({"source":observation.url,"undated":len(missing),
                       "fields":dict(fields.most_common(8)),"raw_date_examples":examples})
    return output[:24]


def trace(discovery):
    return [{"url":o.url,"final_url":o.final_url,"kind":o.kind.value,
             "parser_id":o.parser_id,"success":o.success,"http_status":o.http_status,
             "items":o.items_found,"dated":o.dated_articles,"recent":o.recent_articles,
             "ms":round(o.duration_ms,2),"bytes":o.content_bytes,"error":o.error,
             "snapshot_revalidated":o.snapshot_revalidated}
            for o in discovery.observations]


async def browser_learning_probe(client, policy, discovery, hours, now, *, renderer=None, transport=None):
    """Observe permitted JS sources once, then test public endpoints by HTTP.

    The browser shares the training request/time/byte budget and pacing.
    Render-only results are reference evidence, not an active HTTP plan.
    """
    from functools import partial
    from fats_news.discovery.browser_recovery import render_page
    from fats_news.discovery.automatic_recovery import browser_report
    from importlib.util import find_spec

    root = policy.root_url
    if (not root.startswith("https://") or not policy.permits(root)
            or blocked(client, policy) or client.resource_limited
            or (renderer is None and find_spec("playwright") is None)):
        return discovery
    budget = dict(max_requests=client.max_requests-client.metrics.http_requests,
        max_total_bytes=client.max_total_bytes-client.metrics.downloaded_bytes,
        max_elapsed_seconds=client.deadline-time.monotonic(),
        max_source_documents=client.max_source_documents-client.source_documents)
    if min(budget.values()) <= 0 or budget["max_requests"] < 3:
        return discovery
    out = await render_page(root, hours, now=now, verify_candidates=8,
        renderer=renderer, transport=transport, client_factory=partial(SiteLearningClient,pacing=client.pacing),
        **budget)
    report = browser_report(out, root, hours, now)
    for key, value in asdict(report.metrics).items():
        if key != "duration_ms":
            setattr(client.metrics,key,getattr(client.metrics,key)+value)
    client.source_documents += report.metrics.parsed_documents
    discovery.browser_status = out["status"]
    discovery.errors.extend(report.errors)
    discovery.truncated = True
    if not report.confirmed:
        return discovery
    # Reject credential-like query parameters and unstable cursors. A captured
    # public endpoint still needs a separate ordinary policy-checked request.
    roots = [u for u in out.get("structured_sources",())
        if policy.in_scope(u) and policy.permits(u) and stable_root(u)
        and u not in discovery.executed_urls
        and not any(re.search(r"token|secret|password|auth|api.?key|session|signature",k,re.I)
                    for k,_ in parse_qsl(urlsplit(u).query))]
    if roots and not blocked(client,policy) and not client.resource_limited:
        probe = await discover_sources(client,roots[:4],policy,hours=hours,now=now,
            max_sources=min(4,len(roots)),follow_indexes=False,reuse_known_dates=True)
        discovery = combine_discoveries(discovery,probe)
    discovery.browser_status = out["status"]
    discovery.browser_only = not bool(confirmed_map(discovery,hours,now))
    discovery.articles.extend(report.articles)
    discovery.truncated = True
    return discovery


@isolated_publication_scan
async def explore(target,hours,now,*,limits=None,transport=None,pacing=None,prior_sources=(),deep=False,cache_path=None):
    """Dedicated profiler: evaluate cheap structured sources before costly HTML.

    All phases share one hard budget. No template guessing, fabricated IDs,
    private API access, or arbitrary cross-origin probes.
    """
    metrics = ScanMetrics()
    started = time.monotonic()
    target = target_origin(target)
    budget = limits or (DEEP_TRAIN_LIMITS if deep else TRAIN_LIMITS)
    if pacing is None:
        pacing = PacingState(min_delay=0.25 if transport is None else 0.0)
    async with SiteLearningClient(metrics=metrics,transport=transport,retries=0,pacing=pacing,**budget) as client:
        if deep:
            from fats_news.discovery.articles import ArticleRequestBudget
            client.article_request_budget=ArticleRequestBudget(160)
        home = await discover_homepage(client,target,feed_directory_limit=64 if deep else 32)
        policy = home.policy
        root = policy.root_url
        zone,calendar = select_publication_settings(root,target)
        bind_publication(root,zone,calendar)
        # Seed only from real page verification; deep reference never reads
        # historical metadata, so coverage comparisons remain independent.
        client.metadata_cache=MetadataCache(cache_path,root,zone,calendar,now,read=False) if cache_path else None
        approved = configured_external_roots(root,target)
        await authorize_external_sources(client,policy,approved)
        warnings = list(home.errors)+list(policy.errors)
        if blocked(client,policy):
            result = SourceDiscovery(errors=warnings,truncated=True)
        else:
            # Explore the cheapest structured paths first. Only expand
            # listings when the observed structured horizon is insufficient.
            try:
                structured = catalog_sources(policy)
                listings = catalog_sources(policy,listing=True)
            except (ValueError,OSError) as exc:
                structured,listings = [],[]
                warnings.append("Catalog hints unavailable: "+type(exc).__name__)
            from fats_news.discovery.individual import ROUTES
            host = urlsplit(root).hostname.removeprefix("www.")
            route = ROUTES.get(host)
            reviewed = [route.root+s for s in route.sources if not s.endswith(".xml")] if route and route.root==root else []
            roots = list(dict.fromkeys(reviewed+listings+home.listing_urls[:3]+[root]))
            roots = [u for u in roots if policy.permits(u) and stable_root(u)][:12 if deep else 6]
            # Explicit feed and news-sitemap advertisements are valuable
            # even when a large generic inventory appears first.
            remembered=[u for u in prior_sources if stable_root(u) and policy.in_scope(u) and policy.permits(u)]
            preferred=list(dict.fromkeys(list(policy.authorized_source_roots)+home.feed_urls+remembered+[
                u for u in structured+home.candidate_urls
                if re.search(r"(?:news|rss|atom|feed)",urlsplit(u).path,re.I)
                and stable_root(u)]))
            candidates=list(dict.fromkeys(preferred+structured+home.candidate_urls))
            first=SourceDiscovery()
            if candidates and not client.resource_limited:
                first=await discover_sources(client,candidates,policy,hours=hours,now=now,
                    max_sources=min(min(64,max(36,len(home.feed_urls)+8)) if deep else 24,budget["max_source_documents"]),follow_indexes=True,
                    prefer_wordpress=True,reserve_recovery=not deep,preferred_root_urls=set(preferred),
                    verify_structured_unknown=deep)
            second=SourceDiscovery()
            if not deep and structured_boundary(first,hours,now) and not first.pagination_incomplete:
                # Deliberately incomplete reference. The operator must opt
                # into provisional activation; do not certify omitted HTML.
                warnings.append("Structured sources span requested horizon; costly listing comparison deferred")
                first.truncated=True
            elif roots and not blocked(client,policy) and not client.resource_limited:
                second=await discover_sources(client,roots,policy,hours=hours,now=now,
                    max_sources=max(1,len(roots)),follow_indexes=False,html_listing_urls=set(roots),
                    reuse_known_dates=True,known_articles=first.articles)
            result=combine_discoveries(first,second)
            result.errors=list(dict.fromkeys(warnings+result.errors))
        if (deep and transport is None and not confirmed_map(result,hours,now)
                and os.getenv("FAST_NEWS_DISABLE_BROWSER_LEARNING")!="1"):
            result=await browser_learning_probe(client,policy,result,hours,now)
        result=normalize_discovery(result,now=now,hours=hours)
        if not blocked(client,policy) and not client.resource_limited and result.browser_status not in (
                "browser_access_restricted","browser_policy_blocked","browser_resource_limit"):
            from fats_news.brain.models import SiteProfile
            await corroborate(result,client,policy,SiteProfile(root),hours,now,deep=deep)
        restricted = (blocked(client,policy) or (not policy.permits(root) and not result.observations)
                      or result.browser_status in ('browser_access_restricted','browser_policy_blocked','browser_resource_limit'))
        result.truncated |= client.resource_limited or restricted
        if client.metadata_cache is not None and not restricted and not client.resource_limited:
            client.metadata_cache.flush()
    metrics.duration_ms = (time.monotonic()-started)*1000
    result=normalize_discovery(result,now=now,hours=hours)
    return result,metrics,root,zone,calendar,restricted


@isolated_publication_scan
async def replay(profile,hours,now,*,requested=None,limits=None,transport=None,pacing=None,article_budget=None,cache_path=None,source_cache_path=None):
    """Only compiled sources plus explicit pagination. Never cold-discover."""
    now = clock(now)
    if article_budget is not None and (type(article_budget)!=int or not 0<=article_budget<=40):
        raise ValueError("Invalid learned article budget")
    if not 1<=hours<=720 or not profile.learned_window_hours or hours>profile.learned_window_hours:
        raise ValueError("Requested hours exceed this learned plan")
    if not replayable_profile(profile):
        raise ValueError("Learned plan contains an unsupported dynamic archive route")
    requested = target_origin(requested or profile.site_url)
    root = profile.site_url
    if not canonical_redirect_allowed(requested,root):
        raise ValueError("Learned origin mismatch")
    metrics = ScanMetrics()
    start = time.monotonic()
    discovery = SourceDiscovery()
    reason = None
    cache=None
    source_cache=None
    execution_profile=profile
    archive_groups=[]
    archive_resolution=[]
    aliases_collapsed=0
    roots = list(dict.fromkeys(s.url for s in planned_sources(profile)))
    # An ordinary learned scan never receives a bigger budget than the
    # replay used for activation. Caller limits can only narrow it.
    budget = {k:min(v,(limits or REPLAY_LIMITS).get(k,v)) for k,v in REPLAY_LIMITS.items()}
    # No stale external authorization or timezone configuration is reused.
    zone,calendar = select_publication_settings(root,requested,saved_zone=profile.publication_timezone,
                                             saved_calendar=profile.publication_calendar)
    approved = configured_external_roots(root,requested)
    if (zone,calendar)!=(profile.publication_timezone,profile.publication_calendar) or approved!=profile.authorized_source_roots:
        reason = "learned_configuration_changed"
    else:
        bind_publication(root,zone,calendar)
        async with SiteLearningClient(metrics=metrics,transport=transport,retries=0,pacing=pacing,**budget) as client:
            if article_budget is not None:
                from fats_news.discovery.articles import ArticleRequestBudget
                client.article_request_budget=ArticleRequestBudget(min(article_budget,int(os.getenv("FAST_NEWS_MAX_ARTICLE_REQUESTS","40"))))
            policy = await discover_robots(client,root,exact_origin=True)
            await authorize_external_sources(client,policy,approved)
            if source_cache_path is not None and not blocked(client,policy):
                from fats_news.discovery.source_snapshot import SourceSnapshotCache
                source_cache=SourceSnapshotCache(source_cache_path)
                client.source_snapshot_cache=source_cache
            if policy.root_url!=root or blocked(client,policy):
                reason = "learned_access_restricted"
                discovery.errors.extend(policy.errors)
            else:
                try:
                    if not static_primary(profile):
                        execution_profile,archive_groups,archive_resolution=await resolve_archives(profile,client,policy,hours,now)
                    roots=list(dict.fromkeys(s.url for s in planned_sources(execution_profile)))
                except ValueError as exc:
                    reason="learned_archive_resolution_failed"
                    discovery.errors.append(str(exc))
                if blocked(client,policy):
                    reason="learned_access_restricted"
                elif client.resource_limited:
                    reason="learned_resource_limit"
                elif any(not policy.source_permits(u) for u in roots):
                    reason="learned_source_policy_changed"
                if reason is None:
                    if cache_path is not None:
                        cache=MetadataCache(cache_path,root,zone,calendar,now)
                        client.metadata_cache=cache
                    discovery=await discover_sources(client,roots,policy,hours=hours,now=now,
                        max_sources=budget["max_source_documents"],follow_indexes=False,html_profile=execution_profile,
                        reuse_known_dates=True)
                    raw_unique=len({a.url for a in discovery.articles})
                    discovery=normalize_discovery(discovery,now=now,hours=hours)
                    aliases_collapsed=raw_unique-len(discovery.articles)
                    if not blocked(client,policy) and not client.resource_limited:
                        await corroborate(discovery,client,policy,execution_profile,hours,now)
                    if blocked(client,policy):
                        reason="learned_access_restricted"
                    elif client.resource_limited:
                        reason="learned_resource_limit"
                    elif cache is not None:
                        cache.flush()
    validation = validate_execution(execution_profile,discovery,checked_at=now,hours=hours)
    # A legitimate zero in a quiet hour is not by itself a reason to run
    # a discovery crawler. Unknown dates, parser drift and limits are.
    bad = [r for r in validation.reasons if r!="empty_recent_result"]
    observed = {o.url:o for o in discovery.observations}
    if any(u not in observed or not observed[u].success for u in roots):
        bad.append("missing_or_failed_planned_source")
    if discovery.pagination_incomplete:
        bad.append("pagination_incomplete")
    articles = result_articles(discovery,hours,now)
    conflicts=[a for a in articles if relevant_conflict(a,hours,now)]
    if conflicts:
        bad.append("publication_conflict")
    if bad and reason is None:
        reason = "learned_plan_needs_revalidation"
    horizon = archive_live_horizon(execution_profile,discovery,archive_groups,now,hours)
    report = DiscoveryReport(root,now,hours,mode=ScanMode.FAST,incomplete=True,
        status=reason or ("learned_results" if any(a.date_status.value=="CONFIRMED" for a in articles) else "learned_no_recent_observed"),
        articles=articles,metrics=metrics,errors=list(discovery.errors),
        window_supported=bool(horizon and reason is None),
        discovered_sources=roots,executed_sources=discovery.executed_urls,
        source_trace=trace(discovery),diagnostic_counts={"article_aliases_collapsed":aliases_collapsed,
            "metadata_cache_hits":len(cache.hits) if cache else 0,"metadata_cache_errors":cache.errors if cache else 0,
            "source_snapshot_hits":source_cache.hits if source_cache else 0,
            "source_snapshot_errors":source_cache.errors if source_cache else 0,
            "window_publication_conflicts":len(conflicts),
            "resolved_publication_conflicts":sum(bool(a.metadata.get("publication_conflict_resolved")) for a in articles)})
    for message in dict.fromkeys("Resolved current archive from "+entry["index"]+": "+", ".join(entry["current"]) for entry in archive_resolution):
        report.errors.append(message)
    if cache and cache.hits:
        report.errors.append(f"Reused recent verified metadata for {len(cache.hits)} currently advertised article URLs; coverage remains unverified.")
    if cache and cache.errors:
        report.errors.append("Metadata cache unavailable; live verification continued.")
    if reason:
        if bad:
            report.errors.append("Execution validation: "+", ".join(dict.fromkeys(bad)))
        report.errors.append("Run site-learn to revalidate this plan; no broad discovery was started.")
    if not horizon:
        report.errors.append("Current source time horizon does not independently establish the full requested window.")
    metrics.duration_ms=(time.monotonic()-start)*1000
    plan=ExecutionPlan(mode=ScanMode.FAST,primary=profile.primary_sources,
        learned_window_hours=profile.learned_window_hours,requested_window_hours=hours,
        reasons=("explicit_learned_plan",))
    return EngineResult(report,plan,profile=profile,validation=validation,
        reasons=list(dict.fromkeys(["explicit_learned_plan","coverage_unverified"]+bad))),discovery,reason,horizon


def confirmed_map(discovery,hours,now):
    return {article_identity(a.url):a.published_at for a in result_articles(discovery,hours,now)
            if a.date_status.value=="CONFIRMED"}


def assessment(reference,candidate,hours,now):
    before,after = confirmed_map(reference,hours,now),confirmed_map(candidate,hours,now)
    shared = before.keys() & after.keys()
    conflicts = sum(before[u]!=after[u] for u in shared)
    # Compare only observed, deduplicated and classified reference results.
    # An incomplete reference never becomes a usable coverage audit.
    # Strict coverage comparisons use final adjudicated article rows,
    # but retain original source observations and completeness flags.
    audit = audit_coverage(reference=replace(reference,articles=result_articles(reference,hours,now)),
        candidate=replace(candidate,articles=result_articles(candidate,hours,now)),checked_at=now,hours=hours)
    reference_conflicts=window_conflicts(reference,hours,now)
    # Never silently promote a reference conflict by dropping its source.
    promoted=sum(article_identity(a.url) in after for a in reference_conflicts)
    conflicts+=promoted
    return {"reference_count":len(before),"replay_count":len(after),
            "matched":len(shared),"missing":len(before.keys()-after.keys()),
            "date_conflicts":conflicts,
            "reference_unresolved_conflicts":len(reference_conflicts),
            "replay_unresolved_conflicts":len(window_conflicts(candidate,hours,now)),
            "reference_conflict_diagnostics":conflict_diagnostics(reference,hours,now),
            "replay_conflict_diagnostics":conflict_diagnostics(candidate,hours,now),
            "observed_recall":len(shared)/len(before) if before else None,
            "reference_usable":audit.usable and not reference_conflicts,
            "audit_passed":audit.usable and audit.passed and not reference_conflicts and not promoted and not window_conflicts(candidate,hours,now),
            "audit_reasons":list(audit.reasons)+(["reference_unresolved_publication_conflicts"] if reference_conflicts else [])}


def partial_reasons_allowed(validation_reasons, execution_reasons, *, hours):
    """Low aggregate date quality is not evidence that every URL is invalid.

    For the primary 24-hour use case, allow individually confirmed rows from
    a successfully parsed source to support an explicitly incomplete plan.
    Access, parser drift, missing sources and other failures still fail closed.
    """
    def acceptable(reason, allowed):
        return reason in allowed or (hours == 24 and reason.startswith("low_date_quality:"))
    return (all(acceptable(r, {"source_budget_exhausted"}) for r in validation_reasons)
            and all(acceptable(r, {"publication_conflict", "source_budget_exhausted",
                                   "pagination_incomplete"}) for r in execution_reasons))


async def train_site(target,windows=(1,24,72),*,path=None,now=None,accept_provisional=False,
                     transport=None,train_limits=None,replay_limits=None,deep=False,cache_path=None,include_results=False):
    target=target_origin(target)
    now=clock(now)
    windows=tuple(sorted(set(windows)))
    if not windows or len(windows)>6 or any(type(h)!=int or not 1<=h<=720 for h in windows):
        raise ValueError("Choose 1–6 learning windows of 1–720 hours")
    path=Path(path or learning_path())
    pacing=PacingState(min_delay=0.25 if transport is None else 0.0)
    _,prior=lookup_plan(target,1,path)
    # Successful reusable structured roots are hints, not permanent bans
    # on other sources. No raw article rows are kept between studies.
    remembered=tuple(dict.fromkeys(x["url"] for x in (prior or {}).get("source_memory",[])
                  if x.get("success") and x.get("kind") in {k.value for k in STRUCTURED}
                  and isinstance(x.get("url"),str)))[:16]
    reference,metrics,root,zone,calendar,restricted=await explore(target,max(windows),now,limits=train_limits,transport=transport,pacing=pacing,prior_sources=remembered,deep=deep,cache_path=cache_path if deep else None)
    reference=normalize_discovery(reference,now=now,hours=max(windows))
    evidence={"origin":target,"canonical_origin":root,"checked_at":now.isoformat(),
              "learning_mode":"deep" if deep else "standard",
              "reference_metrics":asdict(metrics),"reference_incomplete":bool(reference.truncated or reference.errors),
              "restricted":restricted,"windows":[],"source_observations":len(reference.observations),
              "browser_status":reference.browser_status,
              "reference_warnings":reference.errors[:20],
              "remembered_source_count":len(remembered),
              "source_memory":[{"url":o.url,"kind":o.kind.value,"success":o.success,
                                "dated":o.dated_articles,"recent":o.recent_articles,
                                "ms":round(o.duration_ms,2),"http_status":o.http_status}
                               for o in reference.observations if stable_root(o.url)][:120],
              "date_diagnostics":date_diagnostics(reference),
              "source_failures":sum(not o.success for o in reference.observations),
              "failure_status_counts":{str(code):sum(not o.success and o.http_status==code for o in reference.observations)
                for code in sorted({o.http_status for o in reference.observations if not o.success and o.http_status is not None})}}
    active=[]
    partial=[]
    stop=restricted
    stop_cause="reference_access_or_transport_failure" if restricted else None
    rejected=set()
    for hours in windows:
        # Report the actual deduplicated observations even if replay must
        # stop for access restrictions. This is not a successful plan.
        proof={"hours":hours,"activated":False,"reference_count":len(confirmed_map(reference,hours,now))}
        evidence["windows"].append(proof)
        if stop:
            proof["status"]="previous_stage_stopped"
            proof["stop_cause"]=stop_cause
            continue
        if reference.browser_only and proof["reference_count"] and accept_provisional:
            proof.update(status="browser_required",partial=True,coverage="unverified")
            continue
        profile=choose_profile(root,reference,hours,now,metrics,zone,calendar)
        profile=learn_url_patterns(profile,[a for a in result_articles(reference,hours,now) if a.date_status.value=="CONFIRMED"])
        alternatives=alternate_profiles(profile,reference,hours,now) or []
        attempts=[]
        best_partial=None
        proof["attempts"]=attempts
        # At most two independent replays per window. Avoid repeating a
        # failed request after access restrictions or hard resource limits.
        proposals=[profile]+alternatives
        for candidate_profile in proposals:
            if len(attempts)>=2:
                break
            if rejected.intersection(s.url for s in planned_sources(candidate_profile)):
                proof.setdefault("status","previously_failed_source")
                continue
            if not candidate_profile.primary_sources:
                proof["status"]="no_verified_recent_source"
                continue
            if not replayable_profile(candidate_profile):
                proof["status"]="dynamic_archive_requires_adapter"
                continue
            result,candidate,reason,horizon=await replay(candidate_profile,hours,now,requested=target,
                transport=transport,limits=replay_limits,pacing=pacing)
            evaluated=assessment(reference,candidate,hours,now)
            attempt={"primary_sources":[s.url for s in candidate_profile.primary_sources],
                     "status":reason or "replay_evaluated",
                     "observed_recall":evaluated["observed_recall"],
                     "date_conflicts":evaluated["date_conflicts"],
                     "live_horizon_support":horizon,
                     "http_requests":result.report.metrics.http_requests,
                     "validation_reasons":list(result.validation.reasons if result.validation else ()),
                     "execution_reasons":list(result.reasons),
                     "executed_roots":list(result.report.discovered_sources)}
            attempts.append(attempt)
            proof.update(evaluated)
            proof["replay_metrics"]=asdict(result.report.metrics)
            proof["live_horizon_support"]=horizon
            proof["validation_reasons"]=attempt["validation_reasons"]
            proof["execution_reasons"]=attempt["execution_reasons"]
            proof["executed_roots"]=attempt["executed_roots"]
            proof["replay_warnings"]=result.report.errors[:20]
            proof["status"]=attempt["status"]
            proof["source_roles"]={role:sum(s.role.value==role for s in candidate_profile.sources)
                                  for role in ("primary","fallback","inventory","exploration")}
            excluded=[{"url":s.url,"role":s.role.value} for s in candidate_profile.sources
                      if s.role.value!="primary" and "publication:corroboration" not in s.coverage_groups]
            proof["excluded_source_count"]=len(excluded)
            proof["excluded_from_normal_scan"]=excluded[:12]
            proof["primary_sources"]=attempt["primary_sources"]
            if reason in ("learned_access_restricted","learned_source_policy_changed","learned_configuration_changed","learned_resource_limit"):
                stop=True
                stop_cause=reason
                break
            good=(reason is None and proof["reference_count"]>0 and proof["observed_recall"]>=.99
                  and proof["date_conflicts"]==0 and horizon
                  and not any(relevant_conflict(a,hours,now) for a in result.report.articles))
            # Return usable confirmed news even if live rotation or limited
            # pagination prevents activation. Keep this in a distinct table,
            # only under explicit --accept-provisional. No fabricated dates.
            valid_reasons=set(attempt["validation_reasons"])
            # A publication conflict is isolated to the affected article.
            # Permit an explicitly partial plan if every returned confirmed
            # timestamp agrees with the reference on overlapping evidence,
            # and only known non-structural degradation remains. Never
            # activate a conflicted plan or promote a reference conflict.
            execution_issues=set(result.reasons)-{"explicit_learned_plan","coverage_unverified"}
            if (accept_provisional and result.report.confirmed and proof["date_conflicts"]==0
                    and reason in (None,"learned_plan_needs_revalidation")
                    and partial_reasons_allowed(valid_reasons,execution_issues,hours=hours)
                    and not (result.validation.failed_sources or result.validation.missing_sources
                             or result.validation.changed_sources)):
                rank=(proof["observed_recall"] or 0,proof["replay_count"],-proof["replay_unresolved_conflicts"],-attempt["http_requests"])
                if best_partial is None or rank>best_partial[0]:
                    saved=dict(proof)
                    saved["status"]="partial_saved"
                    saved["activated"]=False
                    saved["partial_saved"]=True
                    saved["coverage"]="unverified"
                    saved["partial_conflict_quarantine"]=bool(proof["replay_unresolved_conflicts"])
                    best_partial=(rank,candidate_profile,saved)
            if good and (proof["audit_passed"] or accept_provisional):
                proof["activated"]=True
                proof["status"]="observed_reference_validated" if proof["audit_passed"] else "provisional_activated"
                active.append((hours,candidate_profile,dict(proof)))
                break
            # Only try a distinct proposal if it omits failed/changed
            # primary roots. Pure horizon failures can try another cohort.
            failed=set(result.validation.failed_sources+result.validation.missing_sources+result.validation.changed_sources) if result.validation else set()
            if failed:
                rejected.update(failed)
        if not proof["activated"] and best_partial is not None and not stop:
            _,partial_profile,partial_proof=best_partial
            partial.append((hours,partial_profile,partial_proof))
            # Top-level metrics must describe the selected partial plan,
            # while attempts keep all alternative evidence.
            proof.update(partial_proof)
            proof["attempts"]=attempts
            proof["partial_plan_sources"]=partial_proof["primary_sources"]
        elif not proof["activated"] and proof.get("status")=="replay_evaluated":
            proof["status"]="observed_recall_below_threshold" if (proof.get("observed_recall") or 0)<.99 else "activation_requirements_not_met"
    # A failed/restricted study must not destroy usable prior plans or
    # remembered source hints. Strict successful retraining explicitly
    # revokes partial plans for its requested windows only.
    if not evidence["source_memory"] and prior:
        evidence["source_memory"]=prior.get("source_memory",[])[:120]
        evidence["source_memory_preserved"]=True
    persist_study(path,target,now,evidence,active,partial if not stop else (),
        revoke_partial_windows=windows if not accept_provisional and not stop else ())
    # Export only on request, after persistence: article URLs/titles never
    # enter the learning database. No request is made by this export.
    if include_results:
        evidence["reference_results"]=[{"url":a.url,"title":a.title,
            "published_at":a.published_at.isoformat(),"date_status":a.date_status.value}
            for a in sorted(result_articles(reference,max(windows),now),
                key=lambda a:a.published_at or datetime.min.replace(tzinfo=timezone.utc),reverse=True)
            if a.date_status.value=="CONFIRMED"]
    return evidence


def mark_partial(result):
    # Preserve underlying failure status for diagnostics. Never report
    # complete coverage or a successful validated refresh for partial plans.
    report=result.report
    if report.status in ("learned_results","learned_no_recent_observed","learned_plan_needs_revalidation"):
        result.reasons.append("partial_replay_status:"+report.status)
        report.status="learned_partial_results"
    report.incomplete=True
    report.coverage_status="unverified"
    report.errors.append("This is an explicitly accepted partial learned plan, not a validated window; confirmed URLs are current but coverage may be incomplete.")
    result.reasons.append("partial_learned_plan")
    return result


async def refresh_site(target,windows=(1,24,72),*,path=None,now=None,transport=None,limits=None,cache_path=None):
    """Check saved plans without changing their training evidence or crawling.

    A health check is not a new independent reference audit. A zero-result
    quiet interval is distinct from a missing or degraded strategy.
    """
    target=target_origin(target)
    now=clock(now)
    windows=tuple(sorted(set(windows)))
    if not windows or len(windows)>6 or any(type(h)!=int or not 1<=h<=720 for h in windows):
        raise ValueError("Choose 1–6 learning windows of 1–720 hours")
    path=Path(path or learning_path())
    pacing=PacingState()
    evidence={"origin":target,"checked_at":now.isoformat(),"mode":"refresh",
              "coverage":"unverified","windows":[]}
    stop=False
    # Refresh the widest saved plan first. An equivalent root cohort can
    # reuse that live result for narrower windows only when all roots are
    # non-paginated structured sources and the live replay was healthy.
    # Pagination and HTML candidates always require their own replay.
    snapshots={}
    for hours in reversed(windows):
        row={"hours":hours,"healthy":False}
        evidence["windows"].append(row)
        if stop:
            row["status"]="previous_stage_stopped"
            continue
        learned,_=lookup_plan(target,hours,path)
        partial_mode=learned is None
        if partial_mode:
            learned=lookup_partial_plan(target,hours,path)
        if not learned:
            row["status"]="site_learning_required"
            continue
        profile,proof=learned
        if not replayable_profile(profile):
            row["status"]="dynamic_archive_requires_adapter"
            continue
        key=(profile.site_url,profile.publication_timezone,profile.publication_calendar,
             profile.authorized_source_roots,replay_key(profile),proof.get("article_budget"))
        cached=None if partial_mode else snapshots.get(key)
        if cached is not None:
            wide,discovery=cached
            validation=validate_execution(profile,discovery,checked_at=now,hours=hours)
            horizon=live_horizon_supports(profile,discovery,checked_at=now,hours=hours)
            recent=confirmed_map(discovery,hours,now)
            if not [r for r in validation.reasons if r!="empty_recent_result"]:
                row.update(status="learned_results" if recent else "learned_no_recent_observed",
                    healthy=horizon,confirmed=len(recent),live_horizon_support=horizon,
                    reused_from_hours=wide,http_requests=0,trained_window=profile.learned_window_hours)
                continue
        result,discovery,reason,horizon=await replay(profile,hours,now,requested=target,
                                                    limits=limits,transport=transport,pacing=pacing,article_budget=proof.get("article_budget"),cache_path=cache_path)
        if partial_mode:
            mark_partial(result)
        row.update(status=result.report.status,healthy=not partial_mode and reason is None and horizon,
            partial=partial_mode,
            confirmed=len(result.report.confirmed),live_horizon_support=horizon,
            metadata_cache_hits=result.report.diagnostic_counts.get("metadata_cache_hits",0),
            http_requests=result.report.metrics.http_requests,duration_ms=round(result.report.metrics.duration_ms,2),
            trained_window=profile.learned_window_hours,
            validation_reasons=list(result.validation.reasons if result.validation else ()),
            warnings=result.report.errors[:12])
        if reason in ("learned_access_restricted","learned_source_policy_changed","learned_configuration_changed","learned_resource_limit"):
            stop=True
        if (not partial_mode and static_primary(profile) and reason is None and horizon and not discovery.edges
                and all(s.kind in STRUCTURED and s.pagination_mode is None for s in planned_sources(profile))
                and all(o.kind in STRUCTURED and o.articles_found==o.dated_articles for o in discovery.observations)):
            snapshots[key]=(hours,discovery)
    evidence["windows"].sort(key=lambda row:row["hours"])
    evidence["http_requests"]=sum(row.get("http_requests",0) for row in evidence["windows"])
    return evidence


def lookup_legacy_replay(target,hours,study,*,brain_path=None):
    """Use existing ordinary Brain evidence only, never launch a new crawler.

    Do not fall back after a recent access/resource/configuration stop.
    A legacy replay remains explicitly provisional and never activates
    SITE-LEARN or passes the independent release gate.
    """
    if not study or study.get("restricted"):
        return None
    terminal={"previous_stage_stopped","learned_access_restricted","learned_resource_limit",
              "learned_source_policy_changed","learned_configuration_changed","optimization_stopped"}
    if any(w.get("status") in terminal for w in study.get("windows",())):
        return None
    path=Path(brain_path or os.getenv("FAST_NEWS_BRAIN_DB") or DEFAULT_DB_PATH).expanduser().resolve()
    if not path.is_file():
        return None
    from fats_news.brain.store import BrainStore
    try:
        profile=BrainStore(path).load(target)
    except (OSError,ValueError,RuntimeError,sqlite3.Error):
        return None
    if (profile is None or not profile.learned_window_hours or profile.learned_window_hours<hours
            or not canonical_redirect_allowed(target_origin(target),profile.site_url)
            or not replayable_profile(profile)):
        return None
    return profile,{"status":"legacy_brain_partial","coverage":"unverified"}


def safe_unlearned_fallback(study,hours):
    """A failed learning run must not disable ordinary discovery forever.

    Only known non-access/non-resource outcomes qualify. Do not retry an
    explicitly restricted or interrupted study through a different route.
    """
    if not study or study.get("restricted"):
        return False
    terminal={"previous_stage_stopped","learned_access_restricted","learned_source_policy_changed",
              "learned_configuration_changed","learned_resource_limit","optimization_stopped"}
    rows=study.get("windows",())
    if any(w.get("status") in terminal for w in rows):
        return False
    eligible={"no_verified_recent_source","observed_recall_below_threshold",
              "activation_requirements_not_met","learned_plan_needs_revalidation",
              "dynamic_archive_requires_adapter","learned_archive_resolution_failed","partial_saved"}
    return bool(rows) and all(w.get("activated") or w.get("status") in eligible for w in rows)


def learned_browser_root(target,hours,study):
    """A stored render-only observation is not a validated HTTP plan."""
    if not study or study.get("restricted") or study.get("browser_status")!="browser_results":
        return None
    root=study.get("canonical_origin")
    if not root or not canonical_redirect_allowed(target_origin(target),root):
        return None
    return root if any(w.get("status")=="browser_required" and w.get("hours",0)>=hours
                       for w in study.get("windows",())) else None


def unavailable_result(target,hours,study,now=None):
    report=DiscoveryReport(target_origin(target),clock(now),hours,mode=ScanMode.RECOVERY,
        status="site_learning_required",incomplete=True,
        errors=["No activated plan supports this window. Run site-learn; broad discovery was not repeated."])
    return EngineResult(report,ExecutionPlan(mode=ScanMode.RECOVERY,requested_window_hours=hours),
        reasons=["site_learning_required"])


def stored_plan_inventory(path=None):
    """Read-only operational inventory, distinct from latest study results."""
    path=Path(path or learning_path()).resolve()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows=[]
        for table,mode in (("learned_plans","active"),("partial_plans","partial")):
            if table not in tables:
                continue
            for origin,hours,checked,raw in db.execute(f"SELECT origin,hours,checked_at,evidence_json FROM {table}"):
                proof=json.loads(raw)
                rows.append({"origin":origin,"hours":hours,"trained_at":checked,"mode":mode,
                    "status":proof.get("status"),"observed_recall":proof.get("observed_recall"),
                    "http_requests":proof.get("replay_metrics",{}).get("http_requests"),
                    "primary_sources":proof.get("primary_sources",[])})
    return sorted(rows,key=lambda r:(r["origin"],r["hours"],r["mode"]))


async def batch_sites(targets,windows,*,workers=3,refresh=False,path=None,deep=False,
                      accept_provisional=False,cache_path=None,transport=None):
    """Run independent publishers in parallel, serializing related host aliases."""
    if not 1<=workers<=8:
        raise ValueError("Choose 1–8 batch workers")
    targets=list(dict.fromkeys(target_origin(u) for u in targets))
    if not targets:
        raise ValueError("No publisher origins supplied")
    path=Path(path or learning_path())
    with closing(connect(path)):
        pass
    sem=asyncio.Semaphore(workers)
    locks={}
    async def run(target):
        host=urlsplit(target).hostname.removeprefix("www.")
        lock=locks.setdefault(host,asyncio.Lock())
        async with lock,sem:
            try:
                if refresh:
                    result=await refresh_site(target,windows,path=path,cache_path=cache_path,transport=transport)
                else:
                    result=await train_site(target,windows,path=path,deep=deep,
                        accept_provisional=accept_provisional,cache_path=cache_path,transport=transport)
                return result
            except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                return {"origin":target,"error":type(exc).__name__+": "+str(exc),"windows":[]}
    results=await asyncio.gather(*(run(target) for target in targets))
    rows=[dict(w,origin=r["origin"]) for r in results for w in r["windows"]]
    return {"mode":"batch_refresh" if refresh else "batch_learn","publishers":len(targets),
        "workers":workers,"healthy_or_activated":sum(bool(w.get("healthy") or w.get("activated")) for w in rows),
        "partial":sum(bool(w.get("partial") or w.get("partial_saved")) for w in rows),
        "requested_windows":len(targets)*len(set(windows)),
        "errors":sum("error" in r for r in results),"results":results}


def compact_batch(evidence):
    return {**{k:v for k,v in evidence.items() if k!="results"},
        "results":[{"origin":r["origin"],**({"error":r["error"]} if "error" in r else {}),
            **{k:r[k] for k in ("restricted","reference_warnings","source_failures","failure_status_counts","date_diagnostics","browser_status") if k in r},
            "windows":[{k:v for k,v in w.items() if k in {
                "hours","status","healthy","activated","partial","partial_saved","confirmed",
                "reference_count","replay_count","observed_recall","date_conflicts",
                "http_requests","duration_ms","metadata_cache_hits","live_horizon_support",
                "stop_cause","validation_reasons","replay_warnings","warnings","primary_sources",
                "execution_reasons","executed_roots","reference_unresolved_conflicts","replay_unresolved_conflicts",
                "reference_conflict_diagnostics","replay_conflict_diagnostics","partial_conflict_quarantine"}
            }|({"http_requests":w["replay_metrics"]["http_requests"],
                "duration_ms":round(w["replay_metrics"]["duration_ms"],2)} if "replay_metrics" in w else {})
            for w in r["windows"]]} for r in evidence["results"]]}


def main(argv=None):
    p=argparse.ArgumentParser(prog="fast-news site-learn",description=__doc__)
    p.add_argument("site",nargs="?")
    p.add_argument("--domains-file",type=Path,help="One publisher origin per line; # comments allowed")
    p.add_argument("--workers",type=int,default=2)
    p.add_argument("--summary",action="store_true",help="Compact batch results; full learning evidence stays in SQLite")
    p.add_argument("--windows",default="24")
    p.add_argument("--confirm-authorized",action="store_true")
    p.add_argument("--accept-provisional",action="store_true",help="Activate a matching bounded replay even if reference coverage is incomplete")
    p.add_argument("--deep",action="store_true",help="Use a deeper bounded reference before validating a reusable plan")
    p.add_argument("--include-results",action="store_true",help="Include current confirmed reference URLs in single-site JSON even if learning stops; not stored in Brain")
    modes=p.add_mutually_exclusive_group()
    modes.add_argument("--show",action="store_true",help="Read latest learning evidence without network access")
    modes.add_argument("--inventory",action="store_true",help="List stored active and partial plans without network access")
    modes.add_argument("--refresh",action="store_true",help="Check existing learned plans without broad discovery")
    args=p.parse_args(argv)
    try:
        if args.include_results and (args.domains_file or args.inventory or args.show or args.refresh):
            p.error("--include-results requires single-site training")
        if args.inventory:
            print(json.dumps(stored_plan_inventory(),indent=2,ensure_ascii=False))
            return 0
        if bool(args.site)==bool(args.domains_file):
            p.error("Supply one site or --domains-file")
        if args.show:
            if not args.site:
                p.error("--show requires one site")
            _,study=lookup_plan(args.site,1)
            print(json.dumps(study or {"status":"not_learned"},indent=2,ensure_ascii=False))
            return 0
        if not args.confirm_authorized:
            p.error("Confirm authorized publisher access before learning")
        windows=tuple(int(x) for x in args.windows.split(","))
        cache_path=None if os.getenv("FAST_NEWS_DISABLE_METADATA_CACHE")=="1" else metadata_path(learning_path())
        if args.domains_file:
            targets=[line.strip() for line in args.domains_file.read_text(encoding="utf-8-sig").splitlines()
                     if line.strip() and not line.lstrip().startswith("#")]
            evidence=asyncio.run(batch_sites(targets,windows,workers=args.workers,refresh=args.refresh,
                deep=args.deep,accept_provisional=args.accept_provisional,cache_path=cache_path))
            print(json.dumps(compact_batch(evidence) if args.summary else evidence,indent=2,ensure_ascii=False,default=str))
            return 0 if evidence["healthy_or_activated"]==evidence["requested_windows"] else 2
        if args.refresh:
            evidence=asyncio.run(refresh_site(args.site,windows,cache_path=cache_path))
            print(json.dumps(evidence,indent=2,ensure_ascii=False,default=str))
            return 0 if all(w["healthy"] for w in evidence["windows"]) else 2
        evidence=asyncio.run(train_site(args.site,windows,accept_provisional=args.accept_provisional,deep=args.deep,cache_path=cache_path,include_results=args.include_results))
        print(json.dumps(evidence,indent=2,ensure_ascii=False,default=str))
        return 0 if any(w["activated"] or w.get("partial_saved") or w.get("status")=="browser_required" for w in evidence["windows"]) else 2
    except (ValueError,OSError,sqlite3.Error) as exc:
        p.error(str(exc))
