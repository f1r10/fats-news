#!/usr/bin/env python3
"""Independent live acceptance for saved SITE-LEARN plans.

No training or metadata cache writes. A truncated reference is never a
passing coverage audit. Observed recall is not total publisher coverage.
"""
import argparse
import asyncio
from datetime import datetime,timezone
import json
from pathlib import Path

from fats_news.brain.site_learning import (
    PacingState, assessment, explore, learning_path, lookup_plan, replay, target_origin, relevant_conflict,
)


async def check_site(target,hours,*,path,now=None,transport=None,max_seconds=5.0,max_requests=80):
    now=now or datetime.now(timezone.utc)
    target=target_origin(target)
    learned,_=lookup_plan(target,hours,path)
    if not learned:
        return {"origin":target,"hours":hours,"pass":False,"status":"no_active_plan"}
    profile,proof=learned
    pacing=PacingState()
    reference,metrics,root,zone,calendar,restricted=await explore(target,hours,now,
        deep=True,transport=transport,pacing=pacing)
    row={"origin":target,"hours":hours,"reference_http_requests":metrics.http_requests,
         "reference_ms":round(metrics.duration_ms,2),"reference_warnings":reference.errors[:20],
         "pass":False}
    if restricted:
        return dict(row,status="reference_access_restricted")
    result,candidate,reason,horizon=await replay(profile,hours,now,requested=target,
        transport=transport,pacing=pacing,article_budget=proof.get("article_budget"))
    evidence=assessment(reference,candidate,hours,now)
    row.update(evidence)
    # Count a timestamp disagreement as a missed exact observation, not a match.
    from fats_news.brain.site_learning import confirmed_map
    reference_map=confirmed_map(reference,hours,now)
    candidate_map=confirmed_map(candidate,hours,now)
    exact={u for u,stamp in reference_map.items() if candidate_map.get(u)==stamp}
    row["exact_publication_matches"]=len(exact)
    row["exact_publication_recall"]=len(exact)/len(reference_map) if reference_map else None
    row.update(status=result.report.status,live_horizon_support=horizon,
        http_requests=result.report.metrics.http_requests,
        duration_ms=round(result.report.metrics.duration_ms,2),warnings=result.report.errors[:20])
    checks={"reference_usable":evidence["reference_usable"],
        "audit_passed":evidence["audit_passed"],
        "observed_recall_at_least_99_percent":(row["exact_publication_recall"] or 0)>=.99,
        "no_date_conflicts":evidence["date_conflicts"]==0,
        "no_live_publication_conflicts":not any(relevant_conflict(a,hours,now) for a in result.report.articles),
        "no_reference_publication_conflicts":evidence["reference_unresolved_conflicts"]==0,
        "healthy_replay":reason is None and horizon,
        "latency_budget":result.report.metrics.duration_ms<=max_seconds*1000,
        "request_budget":result.report.metrics.http_requests<=max_requests}
    row["checks"]=checks
    row["pass"]=all(checks.values())
    return row


async def run(args):
    targets=list(dict.fromkeys(target_origin(u.strip()) for u in args.domains_file.read_text(encoding="utf-8-sig").splitlines()
                              if u.strip() and not u.lstrip().startswith("#")))
    if not targets:
        raise ValueError("No publishers")
    rows=[]
    # Deliberately sequential per publisher/window to avoid multiplying
    # independent reference traffic. Normal batch operations are parallel.
    for target in targets:
        for h in args.windows:
            try:
                row=await check_site(target,h,path=args.db,max_seconds=args.max_seconds,max_requests=args.max_requests)
            except (OSError,ValueError,RuntimeError) as exc:
                row={"origin":target,"hours":h,"pass":False,"status":"error","error":str(exc)}
            rows.append(row)
            if row["status"] in ("reference_access_restricted","learned_access_restricted","learned_resource_limit"):
                break
    expected=len(targets)*len(args.windows)
    return {"publishers":len(targets),"expected_windows":expected,"tested_windows":len(rows),
            "passed_windows":sum(r["pass"] for r in rows),"pass":len(rows)==expected and all(r["pass"] for r in rows),
            "results":rows}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domains-file",type=Path,required=True)
    parser.add_argument("--db",type=Path,default=learning_path())
    parser.add_argument("--windows",default="1,24,72")
    parser.add_argument("--max-seconds",type=float,default=5)
    parser.add_argument("--max-requests",type=int,default=80)
    parser.add_argument("--confirm-authorized",action="store_true",required=True)
    parser.add_argument("--output",type=Path,default=Path("site-learn-acceptance.json"))
    args=parser.parse_args()
    try:
        args.windows=tuple(sorted(set(int(x) for x in args.windows.split(","))))
        if not args.windows or len(args.windows)>6 or any(not 1<=h<=720 for h in args.windows):
            raise ValueError("Invalid windows")
        if not 0<args.max_seconds<=45 or not 1<=args.max_requests<=80:
            raise ValueError("Invalid acceptance budgets")
        report=asyncio.run(run(args))
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
        print(json.dumps({k:v for k,v in report.items() if k!="results"},indent=2))
        return 0 if report["pass"] else 2
    except (ValueError,OSError) as exc:
        parser.error(str(exc))


if __name__=="__main__":
    raise SystemExit(main())
