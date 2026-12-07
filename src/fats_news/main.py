import os
import argparse
import asyncio
import json

from dataclasses import asdict

from fats_news.brain.store import BrainStore
from fats_news.engine import NewsEngine, EngineResult
from fats_news.brain.planner import ExecutionPlan
from fats_news.core.models import DiscoveryReport, ScanMode
from fats_news.discovery.alternative_sources import approved_feeds, lookup_index, scan_approved_feeds
from fats_news.discovery.structured_lists import load_json_lists
from fats_news.discovery.automatic_recovery import automatic_scan


def build_parser():

    parser = argparse.ArgumentParser(
        prog="fast-news",

        description=(
            "Universal adaptive news discovery engine"
        ),
    )

    parser.add_argument(
        "url",

        nargs="?",

        help="Target news website URL",
    )

    parser.add_argument(
        "--time",
        "--hours",

        dest="hours",

        type=int,

        default=24,

        help="Publication window in hours",
    )

    parser.add_argument(
        "--audit",

        action="store_true",

        help="Compare fast scan against wider discovery",
    )

    parser.add_argument(
        "--cold",

        action="store_true",

        help="Ignore saved strategy without overwriting it",
    )

    parser.add_argument(
        "--no-learn",

        action="store_true",

        help="Do not update Brain",
    )

    parser.add_argument("--learned-only",action="store_true",
        help="Require a saved SITE-LEARN strategy; do not attempt bounded ordinary recovery")

    parser.add_argument(
        "--brain-stats",

        action="store_true",

        help="Show Brain database statistics",
    )

    parser.add_argument(
        "--json",

        action="store_true",

        help="Return machine-readable JSON",
    )

    parser.add_argument(
        "--limit",

        type=int,

        default=None,

        help="Limit displayed articles, not discovery",
    )

    parser.add_argument("--max-requests", type=int, default=500,
                        help="Shared HTTP request limit per scan")
    parser.add_argument("--max-bytes", type=int, default=100 * 1024 * 1024,
                        help="Shared decoded response byte limit per scan")
    parser.add_argument("--max-seconds", type=float, default=120.0,
                        help="Shared elapsed time limit per scan")
    parser.add_argument("--max-source-documents", type=int, default=150,
                        help="Shared source document limit per scan")

    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--direct-only", action="store_true",
                         help="Use adaptive direct discovery even if approved feeds are configured")
    sources.add_argument("--index-fallback", action="store_true",
                         help="If direct discovery is incomplete or empty, query the independent GDELT index")
    sources.add_argument("--index-only", action="store_true",
                         help="Query GDELT only; do not contact the publisher or change Brain")
    sources.add_argument("--feed-directory",action="store_true",
                         help="Discover publisher-advertised feeds and read snapshots only; no article crawling")
    sources.add_argument("--feeds-only", action="store_true",
                         help="Read explicitly approved publisher feeds without crawling article pages")
    parser.add_argument("--feed", action="append", default=[],
                        help="Approved HTTPS feed endpoint (repeat with --feeds-only); otherwise read local config")

    parser.add_argument("--no-browser", action="store_true", help="Disable automatic browser recovery")
    parser.add_argument("--open-on-failure", action="store_true", help="Open normal browser for manual review after automatic scan returns no confirmed news")

    return parser


def print_report(result, limit=None):

    report = result.report

    metrics = report.metrics

    print("========== FAST NEWS ==========")

    print("Target:", report.target_url)

    print("Mode:", report.mode.value)
    print("Status:", report.status)
    print("Incomplete:", report.incomplete)
    print("Coverage:", report.coverage_status)
    print("Observation:", report.observation_outcome)
    print("Window supported:", report.window_supported)
    print("Observation reasons:", ", ".join(report.observation_reasons) or "none")

    print(
        "Checked at:",
        report.checked_at.isoformat(),
    )

    print(
        "Time window:",
        report.time_window_hours,
        "hours",
    )

    print()

    print("========== RESULTS ==========")

    print("Total unique:", len(report.articles))

    for key, value in report.counts.items():

        print(f"{key}: {value}")

    print()

    print("========== PERFORMANCE ==========")

    print(
        f"Duration: {metrics.duration_ms:.2f} ms"
    )

    print(
        "HTTP requests:",
        metrics.http_requests,
    )

    print(
        "Downloaded body:",
        f"{metrics.downloaded_bytes / 1024:.2f} KiB",
    )

    print(
        "Parsed documents:",
        metrics.parsed_documents,
    )

    print(
        "Executed sources:",
        metrics.executed_sources,
    )

    print(
        "Skipped known sources:",
        metrics.skipped_sources,
    )

    print(
        f"Brain time: "
        f"{metrics.brain_duration_ms:.2f} ms"
    )

    print(
        f"Parsing time: "
        f"{metrics.parsing_duration_ms:.2f} ms"
    )

    print()

    print("========== BRAIN ==========")

    print(
        "Strategy saved:",
        result.brain_saved,
    )

    if result.profile is not None:

        profile = result.profile

        print("Revision:", profile.revision)

        print("Scans:", profile.scans)

        print("Known sources:", len(profile.sources))

        print(
            "Primary:",
            len(profile.primary_sources),
        )

        print(
            "Fallback:",
            len(profile.fallback_sources),
        )

        print(
            "Inventory:",
            len(profile.inventory_sources),
        )

        print(
            "Last measured reference recall:",
            profile.coverage_estimate,
        )

    print("Reasons:", ", ".join(result.reasons))

    if result.audit is not None:

        print()

        print("========== COVERAGE AUDIT ==========")

        print("Usable:", result.audit.usable)

        print("Passed:", result.audit.passed)

        print("Recall:", result.audit.recall)

        print(
            "Missing:",
            result.audit.missing_count,
        )

    if report.external_source_hints:
        print()
        print("========== EXTERNAL SOURCE HINTS (NOT AUTHORIZATION) ==========")
        for url in report.external_source_hints:
            print(url)
    if report.authorized_source_roots:
        print()
        print("========== AUTHORIZED EXTERNAL SOURCE ROOTS ==========")
        for url in report.authorized_source_roots:
            print(url)

    if report.errors:

        print()

        print("========== WARNINGS ==========")

        for error in report.errors:

            print(error)

    print()

    print("========== CONFIRMED NEWS ==========")

    articles = report.confirmed

    if limit is not None:

        articles = articles[:limit]

    for article in articles:

        print(
            article.published_at.isoformat(),
            "|",
            article.title or "(untitled)",
        )

        print(article.url)


def main():
    import sys
    if len(sys.argv)>1 and sys.argv[1]=="site-learn":
        from fats_news.brain.site_learning import main as learn
        raise SystemExit(learn(sys.argv[2:]))

    parser = build_parser()

    args = parser.parse_args()

    if args.brain_stats:

        stats = BrainStore().stats()

        if args.json:

            print(json.dumps(stats, indent=2))

        else:

            print("========== BRAIN DATABASE ==========")

            for key, value in stats.items():

                print(f"{key}: {value}")

        return

    if not args.url:

        parser.error("Target URL is required")

    if args.hours < 1:

        parser.error("Time window must be positive")

    if args.limit is not None and args.limit < 0:

        parser.error("Limit cannot be negative")

    if min(args.max_requests, args.max_bytes, args.max_seconds,
           args.max_source_documents) <= 0:
        parser.error("Resource limits must be positive")

    if args.feed and not args.feeds_only:
        parser.error("--feed requires --feeds-only")
    if (args.index_only or args.feeds_only or args.feed_directory) and (args.cold or args.audit):
        parser.error("--cold and --audit are for direct publisher discovery")
    if (args.index_only or args.index_fallback) and args.hours > 720:
        parser.error("Index lookup supports at most 720 hours")
    limits = dict(max_requests=args.max_requests, max_total_bytes=args.max_bytes,
                  max_elapsed_seconds=args.max_seconds, max_source_documents=args.max_source_documents)
    index = None
    browser = None
    automatic_feeds = []
    json_lists = []
    if not any((args.direct_only, args.feeds_only, args.feed_directory, args.index_only,
                args.index_fallback, args.cold, args.audit)):
        try:
            automatic_feeds = approved_feeds(args.url, optional=True)
            json_lists = load_json_lists(args.url)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    automatic = not any((args.direct_only, args.feeds_only, args.feed_directory, args.index_only,
                         args.index_fallback, args.cold, args.audit, args.no_browser))
    if args.open_on_failure and not automatic:
        parser.error("--open-on-failure requires automatic browser mode")
    learned = study = None
    partial_mode=False
    if not any((args.direct_only,args.feeds_only,args.feed_directory,args.index_only,args.index_fallback,args.cold,args.audit,args.open_on_failure,
                automatic_feeds,json_lists)):
        from fats_news.brain.site_learning import lookup_plan, lookup_partial_plan, replay, mark_partial, unavailable_result, learning_path, lookup_legacy_replay
        from fats_news.discovery.metadata_cache import metadata_path
        import sqlite3
        try:
            learned,study=lookup_plan(args.url,args.hours)
            if not learned and study:
                learned=lookup_partial_plan(args.url,args.hours)
                partial_mode=learned is not None
                if not learned:
                    learned=lookup_legacy_replay(args.url,args.hours,study)
                    partial_mode=learned is not None
        except (ValueError,OSError,RuntimeError,sqlite3.Error) as exc:
            parser.error(str(exc))
    if learned:
        profile,proof=learned
        try:
            cache_path=None if args.no_learn or os.getenv("FAST_NEWS_DISABLE_METADATA_CACHE")=="1" else metadata_path(learning_path())
            from fats_news.discovery.source_snapshot import snapshot_path
            snapshots=None if args.no_learn or os.getenv("FAST_NEWS_DISABLE_SOURCE_CACHE")=="1" else snapshot_path(learning_path())
            result,_,_,_=asyncio.run(replay(profile,args.hours,None,requested=args.url,limits=limits,article_budget=proof.get("article_budget"),cache_path=cache_path,source_cache_path=snapshots))
        except (ValueError,OSError,RuntimeError) as exc:
            parser.error(str(exc))
        if partial_mode:
            mark_partial(result)
        result.reasons.append("trained_window:"+str(profile.learned_window_hours))
        result.reasons.append("training_status:"+proof["status"])
    elif study:
        from fats_news.brain.site_learning import safe_unlearned_fallback, learned_browser_root
        browser_root=learned_browser_root(args.url,args.hours,study) if automatic else None
        if browser_root:
            from fats_news.discovery.browser_recovery import render_page
            from fats_news.discovery.automatic_recovery import browser_report
            from datetime import datetime, timezone
            now=datetime.now(timezone.utc)
            rendered=asyncio.run(render_page(browser_root,args.hours,now=now,verify_candidates=8,**limits))
            result=EngineResult(browser_report(rendered,browser_root,args.hours,now),
                ExecutionPlan(mode=ScanMode.BROWSER),reasons=["learned_browser_required","coverage_unverified"])
            browser={"attempted":True,"route":"learned_browser_required","status":rendered["status"],
                     "confirmed":len(result.report.confirmed),"metrics":rendered["metrics"]}
        elif not args.learned_only and safe_unlearned_fallback(study,args.hours):
            # One bounded ordinary engine attempt, not a full deep study or
            # automatic browser cascade. Preserve the SITE-LEARN database.
            caps=dict(max_requests=80,max_total_bytes=32*1024*1024,max_elapsed_seconds=20,max_source_documents=40)
            recovery_limits={k:min(v,caps[k]) for k,v in limits.items()}
            try:
                result=asyncio.run(NewsEngine(**recovery_limits).scan(args.url,hours=args.hours,no_learn=args.no_learn))
            except (ValueError,OSError) as exc:
                parser.error(str(exc))
            result.reasons.append("bounded_unlearned_fallback")
            result.report.errors.append("No compatible SITE-LEARN plan; performed one bounded ordinary discovery attempt.")
        else:
            result=unavailable_result(args.url,args.hours,study)
    elif args.feed_directory:
        try:
            report=asyncio.run(scan_approved_feeds(args.url,args.hours,[],discover_directory=True,**limits))
        except (ValueError,OSError) as exc:
            parser.error(str(exc))
        result=EngineResult(report=report,plan=ExecutionPlan(mode=ScanMode.FEEDS),
                            reasons=["advertised_feed_snapshots","brain_unchanged"])
    elif args.index_only:
        index = asyncio.run(lookup_index(args.url, args.hours, max_requests=args.max_requests,
            max_total_bytes=args.max_bytes, max_elapsed_seconds=args.max_seconds))
        report = DiscoveryReport(args.url, index.checked_at, args.hours,
                                 mode=ScanMode.INDEX, status="index_only", incomplete=True)
        result = EngineResult(report=report, plan=ExecutionPlan(mode=ScanMode.INDEX),
                              reasons=["direct_scan_not_requested"])
    else:
        configured = bool(args.feeds_only or automatic_feeds or json_lists)
        async def normal(budget, now=None):
            clock = {"now": now} if now is not None else {}
            if configured:
                feeds = automatic_feeds if json_lists else automatic_feeds or approved_feeds(args.url, args.feed)
                report = await scan_approved_feeds(args.url, args.hours, feeds, **budget, **clock,
                    **({"json_lists": json_lists} if json_lists else {}))
                return EngineResult(report=report, plan=ExecutionPlan(mode=ScanMode.FEEDS),
                    reasons=["configured_approved_feed_snapshots" if automatic_feeds or json_lists
                             else "explicit_approved_feed_snapshots", "brain_unchanged"])
            return await NewsEngine(**budget).scan(args.url, hours=args.hours, force_cold=args.cold,
                force_audit=args.audit, no_learn=args.no_learn, **clock)
        try:
            if automatic:
                result, browser = asyncio.run(automatic_scan(args.url, args.hours, limits, normal,
                    no_learn=args.no_learn, prefer_browser=not configured, open_on_failure=args.open_on_failure))
            else:
                result = asyncio.run(normal(limits))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        if args.index_fallback and (result.report.incomplete or not result.report.confirmed):
            index = asyncio.run(lookup_index(result.report.target_url, args.hours,
                now=result.report.checked_at, exclude=[a.url for a in result.report.confirmed],
                max_requests=args.max_requests, max_total_bytes=args.max_bytes,
                max_elapsed_seconds=args.max_seconds))

    if args.json:

        payload = asdict(result)
        payload["report"]["observation_outcome"]=result.report.observation_outcome
        payload["report"]["observation_reasons"]=result.report.observation_reasons
        if browser is not None:
            payload["browser"] = browser
        if index is not None:
            payload["index"] = asdict(index)
            if args.limit is not None:
                payload["index"]["articles"] = payload["index"]["articles"][:args.limit]

        if args.limit is not None:

            payload["report"]["articles"] = (
                payload["report"]["articles"][:args.limit]
            )

        print(
            json.dumps(
                payload,

                ensure_ascii=False,

                indent=2,

                default=str,
            )
        )

    else:

        print_report(
            result,
            limit=args.limit,
        )
        if browser is not None:
            print("\n========== AUTOMATIC BROWSER ==========")
            for k, v in browser.items():
                print(f"{k}: {v}")
        if index is not None:
            print("\n========== INDEPENDENT INDEX RESULTS ==========")
            print("Provider:", index.provider)
            print("Status:", index.status)
            print("INDEX_DISCOVERED:", len(index.articles))
            print("Duration:", f"{index.metrics.duration_ms:.2f} ms")
            print("HTTP requests:", index.metrics.http_requests)
            print("Index timestamps are observation times, NOT publisher publication dates.")
            for warning in index.warnings:
                print("Warning:", warning)
            for article in index.articles[:args.limit]:
                print(article["seen_at"], "|", article["title"] or "(untitled)")
                print(article["url"])



if __name__ == "__main__":

    main()
