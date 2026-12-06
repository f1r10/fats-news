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
from fats_news.brain.coverage import audit_coverage, validate_execution
from fats_news.brain.patterns import learn_url_patterns
from fats_news.brain.planner import ExecutionPlan
from fats_news.brain.store import DEFAULT_DB_PATH, site_key, encode_profile, decode_profile
from fats_news.brain.temporal import live_horizon_supports
from fats_news.core.client import HTTPClient, ScanResourceLimit
from fats_news.core.coverage_budget import archive_partition
from fats_news.core.models import DiscoveryReport, ScanMetrics, ScanMode
from fats_news.core.publication_context import (
    bind_publication, isolated_publication_scan, select_publication_settings,
)
from fats_news.discovery.canonical import canonical_redirect_allowed
from fats_news.discovery.federation import configured_external_roots, authorize_external_sources
from fats_news.discovery.homepage import discover_homepage, discover_robots, USER_AGENT
from fats_news.discovery.publisher_catalog import catalog_sources
from fats_news.discovery.sources import SourceDiscovery, discover_sources, sitemap_sample_family
from fats_news.engine import EngineResult, combine_discoveries
from fats_news.parsers.dates import classify_articles
from fats_news.parsers.merge import merge_articles

SCHEMA = """
CREATE TABLE IF NOT EXISTS studies (
    origin TEXT PRIMARY KEY, checked_at TEXT NOT NULL, evidence_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learned_plans (
    origin TEXT NOT NULL, hours INTEGER NOT NULL,
    checked_at TEXT NOT NULL, profile_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
    PRIMARY KEY (origin,hours)
);
"""
REPLAY_LIMITS = dict(max_requests=80, max_total_bytes=32*1024*1024,
                     max_elapsed_seconds=45, max_source_documents=40)
TRAIN_LIMITS = dict(max_requests=240, max_total_bytes=100*1024*1024,
                    max_elapsed_seconds=180, max_source_documents=120)


def learning_path():
    explicit = os.getenv("FAST_NEWS_SITE_LEARN_DB")
    brain = Path(os.getenv("FAST_NEWS_BRAIN_DB") or DEFAULT_DB_PATH).expanduser().resolve()
    path = Path(explicit).expanduser().resolve() if explicit else brain.with_name(brain.stem+".site-learn.sqlite3")
    if path == brain:
        raise ValueError("Site-learning database must be separate from ordinary Brain")
    return path


class PacingState:
    """One shared scheduling state across training and its independent replays."""
    def __init__(self):
        self.delays = {}
        self.last = {}
        self.locks = {}


class SiteLearningClient(HTTPClient):
    def __init__(self, *, pacing=None, **kwargs):
        super().__init__(**kwargs)
        self.pacing = pacing if pacing is not None else PacingState()

    async def _request_once(self, url):
        from urllib.robotparser import RobotFileParser
        key = site_key(str(url))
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
        delay = state.delays.get(key,0)
        if not delay:
            return await send()
        lock = state.locks.setdefault(key,asyncio.Lock())
        async with lock:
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


def persist_study(path,origin,now,evidence,plans):
    """Replace only successfully revalidated window plans, atomically.

    A failed study never erases a previous working plan. The latest study
    remains inspectable independently of the active plan.
    """
    with closing(connect(path)) as db, db:
        db.execute("INSERT OR REPLACE INTO studies VALUES (?,?,?)",
                   (origin,now.isoformat(),json.dumps(evidence,allow_nan=False)))
        for hours,profile,proof in plans:
            db.execute("INSERT OR REPLACE INTO learned_plans VALUES (?,?,?,?,?)",
                       (origin,hours,now.isoformat(),encode_profile(profile),json.dumps(proof,allow_nan=False)))


def blocked(client,policy):
    return (not policy.allowed or policy.federation_failed
            or client.access_denial_seen or client.access_blocked(policy.root_url)
            or client.rate_limited(policy.root_url) or client.server_failure_seen)


def planned_sources(profile):
    return (*profile.primary_sources,*(s for s in profile.fallback_sources
                    if "publication:corroboration" in s.coverage_groups))


def static_primary(profile):
    """V1 does not freeze date-specific/numbered archive leaves.

    A dynamic archive resolver will need its own evidence and replay rules.
    """
    for source in planned_sources(profile):
        p = urlsplit(source.url)
        if (archive_partition(source.url) is not None
                or sitemap_sample_family(source.url) is not None
                or re.search(r"/(?:19|20)\d{2}/\d{1,2}(?:/\d{1,2})?(?:/|$)",p.path)
                or any(k.lower() in {"date","day","month","year","pageindex","pagenumber","page","offset"}
                       for k,_ in parse_qsl(p.query))):
            return False
    return bool(profile.primary_sources)


def result_articles(discovery,hours,now):
    return classify_articles(merge_articles(discovery.articles),hours=hours,now=now)


def trace(discovery):
    return [{"url":o.url,"final_url":o.final_url,"kind":o.kind.value,
             "parser_id":o.parser_id,"success":o.success,"http_status":o.http_status,
             "items":o.items_found,"dated":o.dated_articles,"recent":o.recent_articles,
             "ms":round(o.duration_ms,2),"bytes":o.content_bytes,"error":o.error}
            for o in discovery.observations]


@isolated_publication_scan
async def explore(target,hours,now,*,limits=None,transport=None,pacing=None):
    """Dedicated profiler: observe listing candidates before broad structured inventory.

    All phases share one hard budget. No template guessing, fabricated IDs,
    private API access, or arbitrary cross-origin probes.
    """
    metrics = ScanMetrics()
    started = time.monotonic()
    target = target_origin(target)
    budget = limits or TRAIN_LIMITS
    async with SiteLearningClient(metrics=metrics,transport=transport,retries=0,pacing=pacing,**budget) as client:
        home = await discover_homepage(client,target)
        policy = home.policy
        root = policy.root_url
        zone,calendar = select_publication_settings(root,target)
        bind_publication(root,zone,calendar)
        approved = configured_external_roots(root,target)
        await authorize_external_sources(client,policy,approved)
        warnings = list(home.errors)+list(policy.errors)
        if blocked(client,policy):
            result = SourceDiscovery(errors=warnings,truncated=True)
        else:
            # Compare explicit HTML routes independently of RSS/sitemap
            # inventory. This differs from normal cold fallback, which
            # only investigates HTML after a zero result.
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
            roots = [u for u in roots if policy.permits(u)][:8]
            first = SourceDiscovery()
            if roots and not client.resource_limited:
                first = await discover_sources(client,roots,policy,hours=hours,now=now,
                    max_sources=max(1,len(roots)),follow_indexes=False,html_listing_urls=set(roots))
            second = SourceDiscovery()
            if not blocked(client,policy) and not client.resource_limited:
                candidates = list(dict.fromkeys(list(policy.authorized_source_roots)+structured+home.candidate_urls))
                candidates = [u for u in candidates if u not in first.executed_urls]
                if candidates:
                    second = await discover_sources(client,candidates,policy,hours=hours,now=now,
                        max_sources=budget["max_source_documents"],follow_indexes=True)
            result = combine_discoveries(first,second)
            result.errors = list(dict.fromkeys(warnings+result.errors))
        restricted = blocked(client,policy) or (not policy.permits(root) and not result.observations)
        result.truncated |= client.resource_limited or restricted
    metrics.duration_ms = (time.monotonic()-started)*1000
    return result,metrics,root,zone,calendar,restricted


@isolated_publication_scan
async def replay(profile,hours,now,*,requested=None,limits=None,transport=None,pacing=None):
    """Only compiled sources plus explicit pagination. Never cold-discover."""
    now = clock(now)
    if not 1<=hours<=720 or not profile.learned_window_hours or hours>profile.learned_window_hours:
        raise ValueError("Requested hours exceed this learned plan")
    if not static_primary(profile):
        raise ValueError("Learned plan contains a dynamic archive route requiring relearning")
    requested = target_origin(requested or profile.site_url)
    root = profile.site_url
    if not canonical_redirect_allowed(requested,root):
        raise ValueError("Learned origin mismatch")
    metrics = ScanMetrics()
    start = time.monotonic()
    discovery = SourceDiscovery()
    reason = None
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
            policy = await discover_robots(client,root,exact_origin=True)
            await authorize_external_sources(client,policy,approved)
            if policy.root_url!=root or blocked(client,policy):
                reason = "learned_access_restricted"
                discovery.errors.extend(policy.errors)
            elif any(not policy.source_permits(u) for u in roots):
                reason = "learned_source_policy_changed"
            else:
                discovery = await discover_sources(client,roots,policy,hours=hours,now=now,
                    max_sources=budget["max_source_documents"],follow_indexes=False,html_profile=profile)
                if blocked(client,policy):
                    reason = "learned_access_restricted"
                elif client.resource_limited:
                    reason = "learned_resource_limit"
    validation = validate_execution(profile,discovery,checked_at=now,hours=hours)
    # A legitimate zero in a quiet hour is not by itself a reason to run
    # a discovery crawler. Unknown dates, parser drift and limits are.
    bad = [r for r in validation.reasons if r!="empty_recent_result"]
    observed = {o.url:o for o in discovery.observations}
    if any(u not in observed or not observed[u].success for u in roots):
        bad.append("missing_or_failed_planned_source")
    if discovery.pagination_incomplete:
        bad.append("pagination_incomplete")
    articles = result_articles(discovery,hours,now)
    if any(a.metadata.get("publication_conflict") for a in articles):
        bad.append("publication_conflict")
    if bad and reason is None:
        reason = "learned_plan_needs_revalidation"
    horizon = live_horizon_supports(profile,discovery,checked_at=now,hours=hours)
    report = DiscoveryReport(root,now,hours,mode=ScanMode.FAST,incomplete=True,
        status=reason or ("learned_results" if any(a.date_status.value=="CONFIRMED" for a in articles) else "learned_no_recent_observed"),
        articles=articles,metrics=metrics,errors=list(discovery.errors),
        discovered_sources=roots,executed_sources=discovery.executed_urls,
        source_trace=trace(discovery))
    if reason:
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
    return {a.url:a.published_at for a in result_articles(discovery,hours,now)
            if a.date_status.value=="CONFIRMED"}


def assessment(reference,candidate,hours,now):
    before,after = confirmed_map(reference,hours,now),confirmed_map(candidate,hours,now)
    shared = before.keys() & after.keys()
    conflicts = sum(before[u]!=after[u] for u in shared)
    # Compare only observed, deduplicated and classified reference results.
    # An incomplete reference never becomes a usable coverage audit.
    audit = audit_coverage(reference=reference,candidate=candidate,checked_at=now,hours=hours)
    return {"reference_count":len(before),"replay_count":len(after),
            "matched":len(shared),"missing":len(before.keys()-after.keys()),
            "date_conflicts":conflicts,
            "observed_recall":len(shared)/len(before) if before else None,
            "reference_usable":audit.usable,"audit_passed":audit.usable and audit.passed,
            "audit_reasons":list(audit.reasons)}


async def train_site(target,windows=(1,24,72),*,path=None,now=None,accept_provisional=False,
                     transport=None,train_limits=None,replay_limits=None):
    target=target_origin(target)
    now=clock(now)
    windows=tuple(sorted(set(windows)))
    if not windows or len(windows)>6 or any(type(h)!=int or not 1<=h<=720 for h in windows):
        raise ValueError("Choose 1–6 learning windows of 1–720 hours")
    path=Path(path or learning_path())
    pacing=PacingState()
    reference,metrics,root,zone,calendar,restricted=await explore(target,max(windows),now,limits=train_limits,transport=transport,pacing=pacing)
    evidence={"origin":target,"canonical_origin":root,"checked_at":now.isoformat(),
              "reference_metrics":asdict(metrics),"reference_incomplete":bool(reference.truncated or reference.errors),
              "restricted":restricted,"windows":[],"source_observations":len(reference.observations),
              "source_failures":sum(not o.success for o in reference.observations),
              "failure_status_counts":{str(code):sum(not o.success and o.http_status==code for o in reference.observations)
                for code in sorted({o.http_status for o in reference.observations if not o.success and o.http_status is not None})}}
    active=[]
    stop=restricted
    for hours in windows:
        proof={"hours":hours,"activated":False}
        evidence["windows"].append(proof)
        if stop:
            proof["status"]="access_restricted"
            continue
        profile=compile_strategy(root,reference,checked_at=now,hours=hours,duration_ms=metrics.duration_ms)
        profile=replace(profile,publication_timezone=zone,publication_calendar=calendar)
        profile=learn_url_patterns(profile,[a for a in result_articles(reference,hours,now) if a.date_status.value=="CONFIRMED"])
        proof["source_roles"]={role:sum(s.role.value==role for s in profile.sources)
                              for role in ("primary","fallback","inventory","exploration")}
        proof["excluded_from_normal_scan"]=[{"url":s.url,"role":s.role.value}
            for s in profile.sources if s.role.value!="primary" and "publication:corroboration" not in s.coverage_groups]
        proof["primary_sources"]=[s.url for s in profile.primary_sources]
        if not profile.primary_sources:
            proof["status"]="no_verified_recent_source"
            continue
        if not static_primary(profile):
            proof["status"]="dynamic_archive_requires_adapter"
            continue
        result,candidate,reason,horizon=await replay(profile,hours,now,requested=target,transport=transport,limits=replay_limits,pacing=pacing)
        proof.update(assessment(reference,candidate,hours,now))
        proof["replay_metrics"]=asdict(result.report.metrics)
        proof["live_horizon_support"]=horizon
        proof["status"]=reason or "replay_evaluated"
        if reason=="learned_access_restricted":
            stop=True
        # A weak reference may support an explicitly accepted *provisional*
        # route, but it never earns a reference-audit claim. A wide window
        # must show live temporal support in both activation modes.
        good=(reason is None and proof["reference_count"]>0 and proof["observed_recall"]>=.99
              and proof["date_conflicts"]==0 and horizon
              and not any(a.metadata.get("publication_conflict") for a in result.report.articles))
        if good and (proof["audit_passed"] or accept_provisional):
            proof["activated"]=True
            proof["status"]="observed_reference_validated" if proof["audit_passed"] else "provisional_activated"
            active.append((hours,profile,dict(proof)))
    persist_study(path,target,now,evidence,active)
    return evidence


def unavailable_result(target,hours,study,now=None):
    report=DiscoveryReport(target_origin(target),clock(now),hours,mode=ScanMode.RECOVERY,
        status="site_learning_required",incomplete=True,
        errors=["No activated plan supports this window. Run site-learn; broad discovery was not repeated."])
    return EngineResult(report,ExecutionPlan(mode=ScanMode.RECOVERY,requested_window_hours=hours),
        reasons=["site_learning_required"])


def main(argv=None):
    p=argparse.ArgumentParser(prog="fast-news site-learn",description=__doc__)
    p.add_argument("site")
    p.add_argument("--windows",default="1,24,72")
    p.add_argument("--confirm-authorized",action="store_true")
    p.add_argument("--accept-provisional",action="store_true",help="Activate a matching bounded replay even if reference coverage is incomplete")
    p.add_argument("--show",action="store_true",help="Read latest learning evidence without network access")
    args=p.parse_args(argv)
    try:
        if args.show:
            _,study=lookup_plan(args.site,1)
            print(json.dumps(study or {"status":"not_learned"},indent=2,ensure_ascii=False))
            return 0
        if not args.confirm_authorized:
            p.error("Confirm authorized publisher access before learning")
        windows=tuple(int(x) for x in args.windows.split(","))
        evidence=asyncio.run(train_site(args.site,windows,accept_provisional=args.accept_provisional))
        print(json.dumps(evidence,indent=2,ensure_ascii=False,default=str))
        return 0 if any(w["activated"] for w in evidence["windows"]) else 2
    except (ValueError,OSError,sqlite3.Error) as exc:
        p.error(str(exc))
