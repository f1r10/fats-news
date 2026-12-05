import asyncio
import time

from collections import Counter
from datetime import datetime, timezone

from fats_news.core.client import HTTPClient
from fats_news.core.models import DateStatus
from fats_news.brain.models import SiteProfile
from fats_news.discovery.homepage import discover_homepage
from fats_news.discovery.sources import discover_sources
from fats_news.discovery.article_candidates import extract_html_links
from fats_news.discovery.articles import extract_articles
from fats_news.parsers.merge import merge_articles
from fats_news.parsers.dates import classify_articles


DOMAINS = (
    "eremnews.com",
    "fanamc.com",
    "fr.euronews.com",
    "france-artsakh.fr",
    "france24.com",
    "franceinfo.fr",
    "gazeta.ru",
    "gencexeber.az",
    "gunaz.tv",
    "hala.jo",
    "hathalyoum.net",
    "iarex.ru",
    "infoplyus.tv",
    "intelligenceonline.fr",
    "interfax-russia.ru",
    "iqraa24.com",
    "iranintl.com",
    "irna.ir",
    "iz.ru",
    "kavkaz-uzel.eu",
    "kavkazr.com",
    "kayhan.ir",
)

SITE_CONCURRENCY = 2
SOURCE_BUDGET = 12
ARTICLE_BUDGET = 8
HOURS = 24


async def inspect_site(domain):

    target = f"https://{domain}/"
    started = time.perf_counter()

    now = datetime.now(timezone.utc)

    output = {
        "domain": domain,
        "status": "UNKNOWN",
    }

    async with HTTPClient(
        global_concurrency=6,
        per_host_concurrency=3,
        max_response_bytes=8 * 1024 * 1024,
        retries=0,
    ) as client:

        homepage = await discover_homepage(
            client,
            target,
        )

        target = homepage.policy.root_url

        output["canonical_origin"] = target

        output["robots_allowed"] = (
            homepage.policy.allowed
        )

        output["feeds"] = len(
            homepage.feed_urls
        )

        output["sitemaps"] = len(
            homepage.sitemap_urls
        )

        output["initial_sources"] = len(
            homepage.candidate_urls
        )

        errors = list(homepage.errors)

        structured = await discover_sources(
            client,
            homepage.candidate_urls,
            homepage.policy,
            hours=HOURS,
            now=now,
            max_sources=SOURCE_BUDGET,
        )

        errors.extend(structured.errors)

        formats = Counter(
            observation.parser_id
            for observation in structured.observations
            if observation.success
        )

        articles = classify_articles(
            merge_articles(structured.articles),
            hours=HOURS,
            now=now,
        )

        confirmed = [
            article
            for article in articles
            if article.date_status == DateStatus.CONFIRMED
        ]

        output["structured_confirmed"] = len(
            confirmed
        )

        output["formats"] = dict(formats)

        output["truncated"] = structured.truncated

        output["html_candidates"] = 0
        output["html_confirmed"] = 0

        # Test HTML extraction when the limited
        # structured discovery produces no recent news.
        if not confirmed and homepage.policy.permits(target):

            try:

                response = await client.get(
                    target,
                    url_guard=homepage.policy.permits,
                )

                if response.status_code == 200:

                    links = extract_html_links(
                        response.content,
                        response.url,
                    )

                    output["html_candidates"] = len(links)

                    extracted = await extract_articles(
                        client,
                        homepage.policy,
                        SiteProfile(site_url=target),
                        links,
                        max_candidates=ARTICLE_BUDGET,
                    )

                    errors.extend(extracted.errors)

                    html_articles = classify_articles(
                        merge_articles(extracted.articles),
                        hours=HOURS,
                        now=now,
                    )

                    output["html_confirmed"] = sum(
                        article.date_status
                        == DateStatus.CONFIRMED
                        for article in html_articles
                    )

            except Exception as exc:

                errors.append(
                    f"HTML probe: {type(exc).__name__}: {exc}"
                )

        if confirmed:

            output["status"] = "STRUCTURED_OK"

        elif output["html_confirmed"] > 0:

            output["status"] = "HTML_OK"

        elif not homepage.policy.allowed:

            output["status"] = "ACCESS_UNAVAILABLE"

        else:

            output["status"] = "NEEDS_DISCOVERY"

        output["requests"] = (
            client.metrics.http_requests
        )

        output["downloaded_mib"] = round(
            client.metrics.downloaded_bytes
            / 1024 / 1024,
            2,
        )

        output["errors"] = errors

    output["duration"] = round(
        time.perf_counter() - started,
        2,
    )

    return output


async def main():

    semaphore = asyncio.Semaphore(
        SITE_CONCURRENCY
    )

    results = []

    async def run(domain):

        async with semaphore:

            try:

                async with asyncio.timeout(90):

                    result = await inspect_site(domain)

            except Exception as exc:

                result = {
                    "domain": domain,
                    "status": "ERROR",
                    "errors": [
                        f"{type(exc).__name__}: {exc}"
                    ],
                }

            results.append(result)

            print()
            print("=" * 65)
            print(
                f"[{len(results)}/{len(DOMAINS)}] "
                f"{domain}"
            )
            print("=" * 65)

            for key, value in result.items():

                if key != "errors":
                    print(f"{key}: {value}")

            errors = result.get("errors", [])

            print("error_count:", len(errors))

            for error in errors[:5]:
                print("WARNING:", error)

    await asyncio.gather(
        *(run(domain) for domain in DOMAINS)
    )

    print()
    print("========== UNIVERSAL COMPATIBILITY SUMMARY ==========")

    statuses = Counter(
        result["status"]
        for result in results
    )

    for status, count in statuses.items():
        print(f"{status}: {count}")

    print()
    print("========== SITE MATRIX ==========")

    for result in sorted(
        results,
        key=lambda item: item["domain"],
    ):

        print(
            f"{result['domain']:<28} | "
            f"{result['status']:<22} | "
            f"structured={result.get('structured_confirmed', 0):<5} | "
            f"html={result.get('html_confirmed', 0):<5} | "
            f"requests={result.get('requests', '-')}"
        )

    print()
    print("Brain modified: False")


asyncio.run(main())
