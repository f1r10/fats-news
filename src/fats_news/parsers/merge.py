from collections import defaultdict
from dataclasses import replace

from fats_news.core.models import Article
from fats_news.parsers.dates import parse_publication_date


def merge_articles(
    articles: list[Article],
) -> list[Article]:
    """
    Deduplicate exact normalized URLs.

    Conflicting publication dates remain unconfirmed.
    """

    groups = defaultdict(list)

    for article in articles:
        groups[article.url].append(article)

    result = []

    for url, candidates in groups.items():

        best = max(
            candidates,
            key=lambda item: (
                item.published_at is not None,
                bool(item.title),
                bool(item.source),
            ),
        )

        dates = {
            published

            for item in candidates

            if (
                published := parse_publication_date(
                    item.published_at
                )
            ) is not None
        }

        # Once contradictory explicit timestamps have been observed in this
        # scan, merging an additional copy cannot erase that evidence.
        conflict = any(item.metadata.get("publication_conflict") for item in candidates)
        for item in candidates:
            for raw in item.metadata.get("publication_candidates", ()):
                parsed = parse_publication_date(raw)
                if parsed is not None:
                    dates.add(parsed)
            for evidence in item.metadata.get("publication_evidence", ()):
                if isinstance(evidence, dict):
                    parsed = parse_publication_date(evidence.get("value"))
                    if parsed is not None:
                        dates.add(parsed)

        metadata = dict(best.metadata)

        metadata["discovery_methods"] = sorted({
            item.discovery_method

            for item in candidates

            if item.discovery_method
        })

        if conflict or len(dates) > 1:

            metadata["publication_conflict"] = True

            metadata["publication_candidates"] = sorted(
                date.isoformat()
                for date in dates
            )
            evidence = set()
            for item in candidates:
                origin = str(item.metadata.get("source_document") or item.source or "")
                had_evidence = False
                for entry in item.metadata.get("publication_evidence", ()):
                    if not isinstance(entry, dict):
                        continue
                    stamp = parse_publication_date(entry.get("value"))
                    if stamp is None:
                        continue
                    had_evidence = True
                    evidence.add((str(entry.get("source_document") or origin),
                                  str(entry.get("field") or ""), stamp.isoformat()))
                stamp = parse_publication_date(item.published_at)
                if stamp is not None and not had_evidence:
                    evidence.add((origin,
                                  str(item.metadata.get("publication_field") or item.discovery_method or ""),
                                  stamp.isoformat()))
            metadata["publication_evidence"] = [
                {"source_document": origin, "field": field, "value": stamp}
                for origin, field, stamp in sorted(evidence)[:32]
            ]

        published_at = (
            next(iter(dates))
            if len(dates) == 1 and not conflict
            else None
        )

        result.append(
            replace(
                best,
                published_at=published_at,
                metadata=metadata,
            )
        )

    return result
