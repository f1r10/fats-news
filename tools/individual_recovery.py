"""Run explicit individual recovery profiles, not generic discovery."""
import argparse
import asyncio
import json
from pathlib import Path
from fats_news.discovery.individual import ROUTES, SPECIAL, scan_individual, scan_special

async def run(sites, hours, limit, workers):
    sem = asyncio.Semaphore(workers)
    async def one(site):
        async with sem:
            try:
                result = await (scan_special(site,hours) if site in SPECIAL else scan_individual(site,hours,limit=limit))
            except Exception as exc:
                result = {'publisher':site,'coverage':'unverified','status':'individual_error','error':type(exc).__name__}
            print(f"{site} | {result.get('method',result.get('status'))} | "
                  f"{result.get('counts',{}).get('CONFIRMED',0)} confirmed | "
                  f"{result.get('metrics',{}).get('http_requests',0)} HTTP",flush=True)
            return result
    return await asyncio.gather(*(one(site) for site in sites))

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--site',action='append',choices=sorted([*ROUTES,*SPECIAL]))
    p.add_argument('--all',action='store_true')
    p.add_argument('--hours',type=int,default=24)
    p.add_argument('--article-limit',type=int,default=24)
    p.add_argument('--workers',type=int,default=3)
    p.add_argument('--confirm-authorized',action='store_true')
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args(argv)
    if not args.confirm_authorized or bool(args.site)==args.all or not (1<=args.hours<=720 and 1<=args.article_limit<=40 and 1<=args.workers<=4):
        p.error('Choose --all or repeated --site, confirm authorized access and use bounded limits')
    if args.output.exists():
        p.error('Choose a new output file; previous observations will not be overwritten')
    sites=list(dict.fromkeys(args.site or [*ROUTES,*SPECIAL]))
    rows=asyncio.run(run(sites,args.hours,args.article_limit,args.workers))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x',encoding='utf-8') as f:
        json.dump({'coverage':'unverified','publishers':rows},f,ensure_ascii=False,indent=2)
    return 0

if __name__=='__main__':
    raise SystemExit(main())
