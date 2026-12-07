#!/usr/bin/env python3
"""Authorization-gated bounded live acceptance. No default publishers.
The operator must verify each publisher's terms, permission and scope first.
Robots and server limits are enforced by the engine, not bypassed here.
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import tempfile
import time
from urllib.parse import urlsplit

from fats_news.brain.store import BrainStore, site_key
from fats_news.engine import NewsEngine

TERMINAL = {'access_denied','access_challenge','rate_limited',
            'robots_unavailable_or_restricted','dns_or_connection_failure',
            'timeout','authorized_source_unavailable','resource_limit','server_unavailable'}


def parse_args():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sites',nargs='+',required=True,help='Explicitly approved HTTPS publisher origins')
    parser.add_argument('--confirm-authorized',action='store_true',required=True,
                        help='Attest that all selected publisher access and configured feeds are authorized')
    parser.add_argument('--hours',type=int,default=24)
    parser.add_argument('--cold-budget',type=int,default=60)
    parser.add_argument('--reference-budget',type=int,default=100)
    parser.add_argument('--reference-max-requests',type=int,default=500)
    parser.add_argument('--reference-max-bytes',type=int,default=100*1024*1024)
    parser.add_argument('--reference-max-seconds',type=float,default=120)
    parser.add_argument('--reference-max-source-documents',type=int,default=150)
    parser.add_argument('--include-confirmed',action='store_true',help='Include exact per-phase URL/date maps for independent comparison; never stored in Brain')
    parser.add_argument('--require-pass',action='store_true',help='Exit nonzero when the strict observed acceptance gate fails')
    parser.add_argument('--pause',type=float,default=15)
    parser.add_argument('--output',type=Path,default=Path('fast_news_live_acceptance.json'))
    args=parser.parse_args()
    if (min(args.hours,args.cold_budget,args.reference_budget,args.reference_max_requests,
            args.reference_max_bytes,args.reference_max_seconds,args.reference_max_source_documents)<=0
        or not math.isfinite(args.pause) or not math.isfinite(args.reference_max_seconds)
        or args.pause<0 or args.reference_budget<args.cold_budget):
        parser.error('Invalid hours, budgets or pause')
    origins=[]
    for entry in args.sites:
        try:
            url=urlsplit(entry)
            if url.scheme!='https' or not url.hostname or url.port not in (None,443) or url.username is not None or url.password is not None or url.path not in ('','/') or url.query or url.fragment:
                raise ValueError('Expected a HTTPS origin, e.g. https://publisher.example/')
            origins.append(site_key(entry))
        except ValueError as exc:
            parser.error(f'{entry}: {exc}')
    if len(set(origins))!=len(origins):
        parser.error('Duplicate publisher origins')
    args.sites=origins
    return args


def publication_map(result):
    return {a.url:a.published_at for a in result.report.confirmed}


def compare(baseline, candidate):
    overlap=baseline.keys() & candidate.keys()
    matched={k for k in overlap if baseline[k]==candidate[k]}
    return {'reference':len(baseline),'matched':len(matched),'missing':len(baseline.keys()-matched),
            'extra':len(candidate.keys()-baseline.keys()),'date_conflicts':len(overlap-matched),
            'recall':len(matched)/len(baseline) if baseline else None,
            'missing_urls':sorted(baseline.keys()-candidate.keys()),
            'missing_exact_urls':sorted(baseline.keys()-matched),
            'extra_urls':sorted(candidate.keys()-baseline.keys()),
            'date_conflict_details':[{'url':k,'reference':baseline[k].isoformat(),
                                      'candidate':candidate[k].isoformat()}
                                     for k in sorted(overlap) if baseline[k]!=candidate[k]]}


def summary(result):
    r=result.report;m=r.metrics
    return dict(status=r.status,mode=r.mode.value,incomplete=r.incomplete,coverage_status=r.coverage_status,
                observation_outcome=getattr(r,"observation_outcome",None),
                observation_reasons=getattr(r,"observation_reasons",None),
                window_supported=getattr(r,"window_supported",None),
                canonical=r.target_url,confirmed=len(r.confirmed),counts=r.counts,
                requests=m.http_requests,decoded_bytes=m.downloaded_bytes,ms=m.duration_ms,
                warnings=list(r.errors),diagnostic_counts=dict(r.diagnostic_counts),reasons=list(result.reasons),brain_saved=result.brain_saved,
                external_source_hints=list(r.external_source_hints),
                source_trace=list(r.source_trace),
                resolved_publication_conflicts=[{'url':a.url, 'resolution':a.metadata.get('publication_resolution'),
                    'candidates':a.metadata.get('publication_candidates', []), 'evidence':a.metadata.get('publication_evidence', [])}
                    for a in r.articles if a.metadata.get('publication_conflict_resolved')],
                publication_conflicts=[{'url':a.url,'candidates':a.metadata.get('publication_candidates',[]),
                                        'evidence':a.metadata.get('publication_evidence',[])}
                                       for a in r.articles if a.metadata.get('publication_conflict')])


async def run_site(target, directory, args):
    row={'site':target,'phases':{}}
    checked_at=datetime.now(timezone.utc)
    row['checked_at']=checked_at.isoformat()
    runs={}
    stop=None
    for name,budget,db,opts in (
        ('COLD',args.cold_budget,directory/'learn.sqlite3',{}),
        ('FAST',args.cold_budget,directory/'learn.sqlite3',{'no_learn':True}),
        ('REFERENCE',args.reference_budget,directory/'reference.sqlite3',{'force_cold':True,'no_learn':True}),
    ):
        if stop:
            row['phases'][name]={'status':'deferred','cause':stop}
            continue
        if name!='COLD' and args.pause:
            await asyncio.sleep(args.pause)
        try:
            limits = {} if name != 'REFERENCE' else dict(max_requests=args.reference_max_requests,
                max_total_bytes=args.reference_max_bytes, max_elapsed_seconds=args.reference_max_seconds,
                max_source_documents=args.reference_max_source_documents)
            result=await NewsEngine(brain=BrainStore(db),max_sources=budget,**limits).scan(target,hours=args.hours,now=checked_at,**opts)
            runs[name]=result
            phase=summary(result)
            if args.include_confirmed:
                phase['confirmed_publications']={u:d.isoformat() for u,d in publication_map(result).items()}
            row['phases'][name]=phase
            if phase['status'] in TERMINAL:
                stop=phase['status']
        except Exception as exc:
            row['phases'][name]={'status':'error','error':f'{type(exc).__name__}: {exc}'}
            stop='error'
    if 'FAST' in runs:
        f=publication_map(runs['FAST'])
        maps={k:publication_map(runs[k]) for k in ('COLD','REFERENCE') if k in runs}
        for k,m in maps.items():
            row[k.lower()+'_fast']=compare(m,f)
        union={}; variants={}
        for phase,m in maps.items():
            for url,stamp in m.items():
                variants.setdefault(url,{})[phase]=stamp
                union.setdefault(url,stamp)
        row['observed_union']=compare(union,f)
        row['observed_union_basis']='COLD and REFERENCE confirmed URLs; FAST-only URLs counted as extra'
        row['all_observed_unique_urls']=len(union.keys() | f.keys())
        conflict_details=[{'url':url, 'dates':{phase:stamp.isoformat() for phase,stamp in stamps.items()}}
                          for url,stamps in sorted(variants.items()) if len(set(stamps.values()))>1]
        row['baseline_date_conflict_details']=conflict_details
        row['baseline_date_conflicts']=len(conflict_details)
        # Evidence is returned only for differing URLs, not stored in Brain.
        conflicting = {d['url'] for d in conflict_details}
        for key in ('cold_fast','reference_fast','observed_union'):
            conflicting.update(d['url'] for d in row.get(key,{}).get('date_conflict_details',[]))
        row['date_conflict_evidence'] = {
            phase: [{'url':a.url,'published_at':a.published_at.isoformat(),
                     'source_document':a.metadata.get('source_document'),
                     'publication_field':a.metadata.get('publication_field'),
                     'discovery_method':a.discovery_method}
                    for a in result.report.confirmed if a.url in conflicting]
            for phase,result in runs.items()
        }
        if 'COLD' in runs and runs['FAST'].report.mode.value=='FAST' and f:
            row['speedup']=runs['COLD'].report.metrics.duration_ms/max(.001,runs['FAST'].report.metrics.duration_ms)
    assess_gate(row)
    return row


def assess_gate(row):
    """Strict observed gate. Diagnostic measurements never manufacture a pass."""
    phases = row['phases']
    eligibility = []
    for name in ('COLD','FAST','REFERENCE'):
        phase = phases.get(name,{})
        if phase.get('status') != 'complete' or phase.get('incomplete', True):
            eligibility.append(f"{name}:{phase.get('status','missing')}")
    if phases.get('FAST',{}).get('mode') != 'FAST' or 'speedup' not in row:
        eligibility.append('not_measurable_fast')
    comparison = row.get('observed_union',{})
    reference = row.get('reference_fast',{})
    if not reference.get('reference',0):
        eligibility.append('reference_empty_or_missing')
    failures = list(eligibility)
    if comparison.get('recall') is None or comparison['recall'] < .99:
        failures.append('observed_union_recall_below_99_or_unknown')
    if reference.get('recall') is None or reference['recall'] < .99:
        failures.append('reference_recall_below_99_or_unknown')
    if (any(row.get(key,{}).get('date_conflicts',0) for key in ('cold_fast','reference_fast','observed_union'))
        or row.get('baseline_date_conflicts',0)):
        failures.append('cross_phase_publication_conflict')
    if any(p.get('publication_conflicts') for p in phases.values()):
        failures.append('unresolved_publication_evidence')
    row['measurement_eligible'] = not eligibility
    row['measurement_exclusions'] = eligibility
    row['observed_gate_passed'] = not failures
    row['gate_failures'] = failures
    return row


def write_report(path, report):
    # Atomic replacement: retain the previous valid report if writing fails.
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.fast-news-acceptance-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(report,stream,ensure_ascii=False,indent=2,allow_nan=False)
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


async def main():
    args=parse_args();started=time.monotonic();rows=[]
    with tempfile.TemporaryDirectory(prefix='fast-news-live-acceptance-') as temp:
        for i,target in enumerate(args.sites):
            directory=Path(temp)/str(i);directory.mkdir()
            row=await run_site(target,directory,args);rows.append(row)
            print(json.dumps(row,ensure_ascii=False),flush=True)
    eligible=[r for r in rows if r['measurement_eligible']]
    speeds=[r['speedup'] for r in eligible]
    speed=statistics.median(speeds) if speeds else None
    actual_fast = [r for r in rows if 'speedup' in r]
    comparable = [r['observed_union'] for r in rows if r.get('observed_union',{}).get('reference',0)>0]
    observed_total = sum(c['reference'] for c in comparable)
    observed_matched = sum(c['matched'] for c in comparable)
    report={'sites':len(rows),'hours':args.hours,'measurement_eligible_sites':len(eligible),
            'reference_limits':{'source_budget':args.reference_budget,'requests':args.reference_max_requests,
                'decoded_bytes':args.reference_max_bytes,'seconds':args.reference_max_seconds,'source_documents':args.reference_max_source_documents},
            'gate_failure_reasons':dict(Counter(reason for r in rows for reason in r.get('gate_failures',[]))),
            'actual_fast_with_news':len(actual_fast),
            'median_actual_fast_speedup':statistics.median(r['speedup'] for r in actual_fast) if actual_fast else None,
            'median_actual_fast_ms':statistics.median(r['phases']['FAST']['ms'] for r in actual_fast) if actual_fast else None,
            'observed_union_measurable_sites':len(comparable),
            'observed_union_reference_urls':observed_total,
            'observed_union_missing_urls':observed_total-observed_matched,
            'weighted_observed_union_recall':observed_matched/observed_total if observed_total else None,
            'observed_union_date_conflicts':sum(c['date_conflicts'] for c in comparable),
            'baseline_date_conflicts':sum(r.get('baseline_date_conflicts',0) for r in rows),
            'median_eligible_speedup':speed,'observed_acceptance_passed':bool(len(eligible)==len(rows) and all(r['observed_gate_passed'] for r in rows) and speed is not None and speed>=5),
            'complete_publisher_coverage_proven':False,'reference_is_bounded':True,
            'production_brain_modified':False,'elapsed_seconds':time.monotonic()-started,
            'phase_statuses':dict(Counter(p['status'] for r in rows for p in r['phases'].values())),
            'rows':rows}
    report['release_decision'] = 'observed_gate_passed' if report['observed_acceptance_passed'] else 'not_validated'
    write_report(args.output,report)
    print(json.dumps({k:v for k,v in report.items() if k!='rows'},indent=2),flush=True)
    print('Report:',args.output.resolve())
    return 2 if args.require_pass and not report['observed_acceptance_passed'] else 0


def offline_row(case, day, hours, phase, result):
    from datetime import timedelta
    now=datetime.fromisoformat(day["now"])
    truth={r["url"]:datetime.fromisoformat(r["published_at"]) for r in day["truth"]
           if now-timedelta(hours=hours)<=datetime.fromisoformat(r["published_at"])<=now}
    actual=publication_map(result)
    comparison=compare(truth,actual)
    return {"site":case["name"],"origin":case["origin"],"checked_at":day["now"],
            "hours":hours,"phase":phase,"limits":case["limits"],
            "cache_mode":"conditional" if phase=="learned_cached" and "source_snapshot_hits" in result.report.diagnostic_counts else "disabled",
            "reference_publications":{k:v.isoformat() for k,v in truth.items()},
            "confirmed_publications":{k:v.isoformat() for k,v in actual.items()},
            "false_confirmations":sorted(k for k in actual if truth.get(k)!=actual[k]),
            **comparison,"measurement":summary(result)}


async def run_offline(fixtures, output, catalog=None):
    """Same immutable response documents and independent UTC truth on each revision."""
    import hashlib
    import subprocess
    import uuid
    import httpx
    from fats_news.brain.site_learning import train_site,lookup_plan,replay,unavailable_result
    import inspect
    cache_supported="source_cache_path" in inspect.signature(replay).parameters
    raw=Path(fixtures).read_bytes()
    corpus=json.loads(raw)
    if corpus.get("schema")!=1:
        raise ValueError("Unsupported fixture schema")
    sha=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()
    rows=[]
    def transport(day):
        def handle(req):
            # No network fallback, even on an unexpected request.
            key=req.url.raw_path.decode("ascii")
            if req.url.host!="fixture.example":
                return httpx.Response(404)
            item=day["responses"].get(key)
            if item is None:
                return httpx.Response(404)
            headers=item.get("headers",{})
            if headers.get("etag") and req.headers.get("if-none-match")==headers["etag"]:
                return httpx.Response(304,headers={"etag":headers["etag"]})
            return httpx.Response(item.get("status",200),text=item["body"],headers=headers)
        return httpx.MockTransport(handle)
    # Isolate all optional config and persistent stores from operator data.
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix="fast-news-replay-") as temp:
        base=Path(temp)
        isolated={k:v for k,v in os.environ.items() if not k.startswith("FAST_NEWS_")}
        isolated.update(FAST_NEWS_PUBLISHER_CATALOG=str(base/"missing.json"),
                        FAST_NEWS_DISABLE_METADATA_CACHE="1")
        with patch.dict(os.environ,isolated,clear=True):
            for case in corpus["cases"]:
                directory=base/case["name"];directory.mkdir()
                training,*heldout=case["days"]
                path=directory/"study.sqlite3"
                limits=case["limits"]
                study=await train_site(case["origin"],(1,24,72),path=path,
                    now=datetime.fromisoformat(training["now"]),transport=transport(training),
                    train_limits=limits,replay_limits=limits,accept_provisional=True)
                for day in heldout:
                    now=datetime.fromisoformat(day["now"])
                    for hours in (1,24,72):
                        result=await NewsEngine(brain=BrainStore(directory/"cold.sqlite3"),
                            transport=transport(day),**limits).scan(case["origin"],hours=hours,
                            now=now,force_cold=True,no_learn=True)
                        rows.append(offline_row(case,day,hours,"unprofiled",result))
                        plan,_=lookup_plan(case["origin"],hours,path)
                        if plan:
                            result,_,_,_=await replay(plan[0],hours,now,requested=case["origin"],
                                limits=limits,transport=transport(day),article_budget=plan[1].get("article_budget"))
                        else:
                            result=unavailable_result(case["origin"],hours,study,now)
                        rows.append(offline_row(case,day,hours,"learned_uncached",result))
                        if plan:
                            kwargs={"source_cache_path":directory/"snapshots.sqlite3"} if cache_supported else {}
                            # Prime with an identical held-out response, not
                            # training data; both revisions perform this phase.
                            await replay(plan[0],hours,now,requested=case["origin"],
                                limits=limits,transport=transport(day),article_budget=plan[1].get("article_budget"),**kwargs)
                            result,_,_,_=await replay(plan[0],hours,now,requested=case["origin"],
                                limits=limits,transport=transport(day),article_budget=plan[1].get("article_budget"),**kwargs)
                        rows.append(offline_row(case,day,hours,"learned_cached",result))
    aggregates=[]
    for h in (1,24,72):
        for phase in ("unprofiled","learned_uncached","learned_cached"):
            group=[r for r in rows if r["hours"]==h and r["phase"]==phase]
            times=[r["measurement"]["ms"] for r in group]
            aggregates.append({"hours":h,"phase":phase,"rows":len(group),
                "matched":sum(r["matched"] for r in group),"missing":sum(r["missing"] for r in group),
                "false_confirmations":sum(len(r["false_confirmations"]) for r in group),
                "incomplete":sum(r["measurement"]["incomplete"] for r in group),
                "requests":sum(r["measurement"]["requests"] for r in group),
                "snapshot_hits":sum(r["measurement"]["diagnostic_counts"].get("source_snapshot_hits",0) for r in group),
                "decoded_bytes":sum(r["measurement"]["decoded_bytes"] for r in group),
                "offline_p50_ms":statistics.median(times),
                "offline_p95_ms":statistics.quantiles(times,n=20,method="inclusive")[18]})
    report={"run_id":uuid.uuid4().hex,"commit_sha":sha,"fixture_sha256":hashlib.sha256(raw).hexdigest(),
            "catalog_sha256":hashlib.sha256(Path(catalog).read_bytes()).hexdigest() if catalog else None,
            "provenance":corpus["provenance"],"network":"MockTransport only","rows":rows,"aggregates":aggregates}
    # Never overwrite a previous measurement.
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    path=output/(report["run_id"]+".json")
    write_report(path,report)
    print(json.dumps({"commit_sha":sha,"run_id":report["run_id"],"aggregates":aggregates},indent=2))
    return report


def replay_gate(base,current):
    if base["fixture_sha256"]!=current["fixture_sha256"] or base["catalog_sha256"]!=current["catalog_sha256"]:
        raise ValueError("Different benchmark inputs")
    def key(r):
        return r["site"],r["checked_at"],r["hours"],r["phase"]
    before={key(r):r for r in base["rows"]}
    after={key(r):r for r in current["rows"]}
    if before.keys()!=after.keys():
        raise ValueError("Different replay row sets")
    def false_pairs(r):
        return {(u,r['confirmed_publications'][u]) for u in r['false_confirmations']}
    regressions=[]
    for k,r in after.items():
        old=before[k]
        if (old["limits"]!=r["limits"] or old["reference_publications"]!=r["reference_publications"]
                or set(r["missing_exact_urls"])-set(old["missing_exact_urls"])
                or false_pairs(r)-false_pairs(old)):
            regressions.append(k)
    warm=[r for r in current["rows"] if r["phase"]=="learned_cached"]
    uncached=[r for r in current["rows"] if r["phase"]=="learned_uncached"]
    for r in warm:
        old=after[(*key(r)[:3],'learned_uncached')]
        if (set(r['missing_exact_urls'])-set(old['missing_exact_urls']) or false_pairs(r)-false_pairs(old)):
            regressions.append((*key(r),'cache_vs_uncached'))
    savings=sum(r["measurement"]["decoded_bytes"] for r in uncached)-sum(r["measurement"]["decoded_bytes"] for r in warm)
    hits=sum(r["measurement"]["diagnostic_counts"].get("source_snapshot_hits",0) for r in warm)
    return {"regressions":regressions,"snapshot_hits":hits,"saved_decoded_bytes":savings,
            "passed":not regressions and (not hits or savings>0)}


def offline_main():
    p=argparse.ArgumentParser(description="Offline replay of saved synthetic HTTP responses")
    p.add_argument("--offline",action="store_true",required=True)
    p.add_argument("--fixtures",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--catalog",type=Path)
    p.add_argument("--compare-base",type=Path,help="Directory containing a single saved base run")
    args=p.parse_args()
    report=asyncio.run(run_offline(args.fixtures,args.output,args.catalog))
    if args.compare_base:
        inputs=list(args.compare_base.glob("*.json"))
        if len(inputs)!=1:
            raise ValueError("Expected one saved baseline")
        gate=replay_gate(json.loads(inputs[0].read_text()),report)
        print(json.dumps({"replay_gate":gate}))
        return 0 if gate["passed"] and gate["snapshot_hits"]>0 else 2
    return 0


if __name__=='__main__':
    import sys
    raise SystemExit(offline_main() if "--offline" in sys.argv else asyncio.run(main()))
