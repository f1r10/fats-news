import argparse
import asyncio
import json

from dataclasses import asdict

from fats_news.brain.store import BrainStore
from fats_news.engine import NewsEngine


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

    result = asyncio.run(
        NewsEngine(max_requests=args.max_requests,
                   max_total_bytes=args.max_bytes,
                   max_elapsed_seconds=args.max_seconds,
                   max_source_documents=args.max_source_documents).scan(
            args.url,

            hours=args.hours,

            force_cold=args.cold,

            force_audit=args.audit,

            no_learn=args.no_learn,
        )
    )

    if args.json:

        payload = asdict(result)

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


if __name__ == "__main__":

    main()
