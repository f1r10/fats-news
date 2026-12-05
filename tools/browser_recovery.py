#!/usr/bin/env python3
"""Local opt-in browser recovery for publicly accessible JavaScript listings.

Network requests use Fast News' existing client and robots policy. An ordinary
user-controlled browser can optionally be opened for manual review on failure.
"""
import argparse
import asyncio
import json
import sys
import webbrowser

from fats_news.discovery.browser_recovery import (
    target_url, may_render, blocked_response, permitted_resource, response_headers,
    result, render_page, chromium_render,
)


async def normal_scan(target, hours):
    proc = await asyncio.create_subprocess_exec(sys.executable, '-m', 'fats_news.main', target, '--time', str(hours), '--json', '--no-browser', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=135)
    except (TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(f'Normal scan failed: {stderr.decode(errors="replace")[:300]}')
    return json.loads(stdout)


async def run(args):
    target = target_url(args.url)
    if args.open_only:
        print(json.dumps({'manual_browser_requested': webbrowser.open(target, new=2), 'target': target, 'automated_scan': False}))
        return
    if not args.confirm_authorized:
        raise ValueError('Automated scans require --confirm-authorized')
    if args.render_only:
        browser = await render_page(target, args.hours, headed=args.headed)
        output = {'direct': None, 'browser': browser}
        if args.open_on_failure and not browser['counts']['CONFIRMED']:
            output['manual_browser_requested'] = webbrowser.open(target, new=2)
        print_output(output, args)
        return
    original = await normal_scan(target, args.hours)
    report = original['report']
    output = {'direct': original, 'browser': None}
    if may_render(report):
        output['browser'] = await render_page(report['target_url'], args.hours, headed=args.headed)
    else:
        output['browser_reason'] = 'normal scan returned confirmed news or status is not eligible for automatic rendering'
    if args.open_on_failure and not any(a.get('date_status') == 'CONFIRMED' for a in report.get('articles', [])) and not (output['browser'] or {}).get('counts', {}).get('CONFIRMED', 0):
        output['manual_browser_requested'] = webbrowser.open(target, new=2)
    print_output(output, args)


def print_output(output, args):
    if args.json:
        print(json.dumps(output, default=str, ensure_ascii=False, indent=2))
        return
    for key in ('direct', 'browser'):
        section = output.get(key)
        if section is None:
            continue
        report = section['report'] if key == 'direct' else section
        rows = [a for a in report.get('articles', []) if a.get('date_status') == 'CONFIRMED']
        print(f'========== {key.upper()} ==========')
        print('Status:', report.get('status'), '| Confirmed:', len(rows))
        print('Metrics:', json.dumps(report.get('metrics', {}), default=str))
        for warning in report.get('warnings', report.get('errors', [])):
            print('Warning:', warning)
        for article in rows[:args.limit]:
            print(article.get('published_at'), '|', article.get('title'))
            print(article['url'])
        if key == 'browser':
            print('Unverified link candidates:', len(report.get('unverified_links', [])))
            print('Coverage: unverified; browser results do not update Brain')
    for key in ('browser_reason', 'manual_browser_requested'):
        if key in output:
            print(key + ':', output[key])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url')
    p.add_argument('--hours', type=int, default=24)
    p.add_argument('--confirm-authorized', action='store_true')
    p.add_argument('--headed', action='store_true', help='Show the isolated renderer window (default headless)')
    p.add_argument('--open-on-failure', action='store_true', help='Open normal user browser for manual review if no confirmed URLs')
    p.add_argument('--render-only', action='store_true', help='Skip ordinary scan; still verify robots and HTTP accessibility before rendering')
    p.add_argument('--json', action='store_true', help='Full separate normal/browser results')
    p.add_argument('--limit', type=int, default=5, help='Display limit only')
    p.add_argument('--open-only', action='store_true', help='Only open normal browser; no automated scan or extraction')
    args = p.parse_args()
    if not 1 <= args.hours <= 720 or args.limit < 0:
        p.error('hours must be 1–720 and limit non-negative')
    try:
        asyncio.run(run(args))
    except (ValueError, RuntimeError, TimeoutError) as exc:
        p.exit(2, f'Error: {exc}\n')


if __name__ == '__main__':
    main()
