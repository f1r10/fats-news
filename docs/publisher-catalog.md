# Publisher catalog and custom JSON discovery

The optional `data/publisher-catalog.json` (or `FAST_NEWS_PUBLISHER_CATALOG`) contains candidate endpoints, not an access allowlist. On COLD, RECOVERY and audit discovery the engine considers exact-origin, robots-permitted catalog hints alongside existing discovery. Standard HTTP budgets and DNS validation remain in force. Existing explicit approved feed/JSON profiles and Brain records are unchanged. A trained profile may need an authorized `--direct-only --audit` scan to discover newly added hints.

The conservative custom JSON parser accepts a single unambiguous article array with explicit publication dates and same-origin links. It recognizes explicit timezone-aware dates or plausible epoch seconds/milliseconds; ambiguous schemas, date conflicts and timezone-less dates are not guessed. Results are provisional snapshots, not proof of completeness. Unknown JSON endpoints must first be advertised by the site or supplied as catalog hints. No arbitrary API probing, browser impersonation or access-policy bypass is added.

## Local catalog schema

```json
{"schema_version":1,"coverage":"unverified","queue":["https://publisher.example/"],"sites":{"https://publisher.example/":{"sources":["https://publisher.example/news/rss.xml"],"provenance":["operator"]}}}
```

The optional catalog is capped at 4 MiB, 10000 exact origins and 16 endpoints per origin. www/apex are counted once in validation; actual access policy uses exact origins. The separately supplied 1000-publisher inventory contains unverified candidates; some have no known endpoint. Source endpoints may be stale, restricted, section-specific or incomplete. Review source permissions before validation and third-party data rights before redistribution. The local catalog is under the ignored `data/` directory, not part of this source patch.

To build a new inventory using public directory snapshots and an optional local News Gatherer archive:

```bash
uv run python tools/build_publisher_catalog.py --download --archive ~/news-gatherer-source.zip --count 1000
```

The importer reads new-discovery URL facts only; it does not execute archive code, import complete profiles or transfer browser, proxy, enumeration, backfill or timezone rules. Alternatively supply local `--rss-directory` and `--domains-csv` inputs. The pinned downloads are checked against Git blob hashes. Rebuilding can change the publisher selection. The supplied curated inventory also uses a local-news domain sample.

## Live validation

```bash
uv run python tools/validate_publishers.py --summary-only
uv run python tools/validate_publishers.py --confirm-authorized --learn --workers 3 --hours 24 --limit 20
```

After reviewing the initial results and permissions, omit `--limit` to process the remaining candidates. Repeating the command resumes unattempted publishers for the same hour interval; denied/failed sites are not automatically retried. Use a different `--journal` for a deliberately new validation round. `--learn` permits normal engine learning; omit it for no-learn mode. The journal stores only aggregate status, counts and performance, not article URLs or content. Per-site default budgets: 100 HTTP requests, 32 MiB decoded data, 60 source documents, 60 seconds, maximum 3 concurrent publishers by default. `--summary-only --require-all` exits 2 unless every queued publisher has returned at least one confirmed URL; even a passing gate does not prove complete coverage or exact recall. No real 1000-publisher validation was performed in the development environment.

## Imported listing fallbacks

News Gatherer `listing_poll.urls` are imported as separate, bounded `listing_sources` hints (up to four URLs per exact origin, including the homepage when explicitly listed). When structured discovery produces no confirmed recent news, these URLs are tried with the existing HTML listing parser and shared article-request budget. They do not execute external parser code, override publication timestamps or bypass robots. Listing snapshots cannot prove completeness. Old catalogs without this optional field remain compatible. The source archive is processed locally and is not committed to the repository.

To import only the supplied archive without downloading more directories or requiring exactly 1000 candidates:

```bash
uv run python tools/build_publisher_catalog.py --archive ~/news-gatherer-source.zip --all --no-priority
```

This produces a local candidate catalog. Review the queue and publisher access policies before running validation.

On optimized discovery, catalog listing roots now run in bounded early batches rather than waiting until sitemap traversal finishes. They share the original hard HTTP, document, byte, deadline and article budgets; reference/audit scans retain broad ordering. This protects a known route from archive starvation without claiming that a partial inventory is complete. A failed early listing is not immediately requested again in the fallback phase.

The importer now selects the authoritative top-level `profiles/` directory (or a single repository-wrapper directory containing it). Nested scratch/profile-generation work trees are ignored, including their stale source hints. General news listing URLs and the homepage are preferred over narrower sections within the four-listing cap. Rebuild a previously imported catalog to remove stale hints; the new archive-only queue may be smaller because draft-only publishers are excluded.

### Large undated sitemap families

Optimized discovery samples large numbered or query-paginated sitemap families (at least 12 advertised siblings). After three successful ordinary undated maps, the remaining non-fresh, non-root siblings may be deferred, provided no informative member was observed. Separate category parameters and origins retain separate quotas. No URL is synthesized, all discovered index edges are retained, and the result remains incomplete with unverified coverage. Explicit broad reference scans still visit the advertised inventory within their own budgets.

Undated news sitemap entries are eligible for the existing bounded article-metadata fallback when structured discovery has no confirmed recent news. The parser verifies publication fields on the linked article, rather than treating sitemap lastmod or article modification dates as publication timestamps. Unknown dates remain unknown; the learned HTML extraction route remains provisional.

For focused retesting, repeat `--site DOMAIN` to select explicit catalog publishers. Use a new `--journal` and the read-only `--baseline-journal` option to compare matched publishers against a prior run. The comparison reports aggregate statuses, news yield, HTTP requests and observed timing ratios; different publication windows mean it cannot measure URL recall or prove causal speedups.

Scoped listing paths such as `/az/latest-news` are prioritized over navigation and ancillary routes when importing a publisher profile. Recent sitemap-index lastmod evidence protects numbered and query-paginated children as well as date-shaped paths from sampling deferral. It remains a scheduling signal, never publication evidence.

### Zero-result publisher recovery (2026-12-06)

Reviewed public listing hints for Masrawy (https://www.masrawy.com/Today and https://www.masrawy.com/channel/news), Al-Sharq (https://al-sharq.com/category/latestNews/1) and Alanbatnews (https://alanbatnews.net/) are prioritized during local archive import. They remain subject to the same access checks. Currency and ancillary pages rank lower. Explicit Arabic/Latin AM/PM and complete day-month-year display timestamps are supported, including the publication labels observed at Alanbatnews and the original article timestamp label at Almamlaka. No timezone is inferred: configure a publisher timezone only after verifying that its displayed timestamps use that zone. A date without a time, update timestamp, or relative time is not sufficient. Source pages: https://alanbatnews.net/article/487469 ; https://www.masrawy.com/news/news_economy/details/2026/8/4/3027844/ ; https://almamlakatv.com/ar/news/209156-وزارة-الأوقاف-تثبيت-حصة-الأردن-لموسم-الحج-بـ-8-آلاف-حاج . No live coverage improvement is asserted by these fixtures.

Explicit catalog listings carrying misleading undated `og:type=article` metadata can still be treated as listings when at least three distinct same-site headline links support that interpretation. This does not change ordinary leaf validation. Calendar-shaped URL paths are used only to prioritize candidate verification for the active scan window; old paths remain eligible within the bounded budget and no article date is derived from a URL.

Validation diagnostics now report aggregate `unknown_date_reasons` from available transient metadata. No raw article timestamps, article list, or title is added. A missing reason is not proof of absence of a publisher timestamp; the parser may not have recognized the field.

For multiple early catalog listing roots, undated HTML pagination is provisionally deferred after two additional advertised pages, leaving the shared request budget for article metadata verification and other roots. Dated listings and explicit broad scans keep the ordinary pagination rules. Learned HTML sources retain the category-versus-leaf disambiguation used during initial discovery.

### Retest the zero-result inventory without repeating access challenges

Use a new validation journal and `--baseline-journal OLD --baseline-empty` to select previously zero-result publishers in recoverable non-access statuses. Known challenge, denial, robots and rate-limit statuses are excluded. For independent index observations, run `python -m tools.validate_index_recovery --catalog CATALOG --baseline-journal OLD --journal INDEX --confirm-authorized`. That tool is sequential, waits at least 15 seconds between lookups, stops on provider failure or rate limits, and stores counts in a separate journal. No publisher requests are made, and index seen timestamps never become confirmed publication dates. This is a separate optional diagnostic, not a way to prove complete publication coverage.

The exact English Xinhua JSON endpoint in the archive uses a reviewed `datasource/publishUrl/publishTime/title` adapter. Unlike generic inference, it can retain known article candidates when the timestamp lacks a verified timezone, then verify at most 12 linked articles using the shared article budget and normal access rules. This mapping never applies to other endpoints or editions. Structured feed diagnostics also retain bounded transient publication-field text for unknown-date classification; raw values are not written to the validation diagnostic output.

V3 live diagnostics showed that fully dated catalog feeds/news sitemaps were followed by large ordinary inventories even after spanning the requested window. Optimized cold scans now defer remaining inventory provisionally when every catalog structured root is successful and fully dated, at least one crosses the cutoff and returns recent news, and no catalog listing, federation or pending pagination requires separate handling. Explicit audits retain broad discovery. For other optimized cold scans, a soft source-document ceiling reserves recovery capacity after root and pagination work. A robots-denied homepage with no executed source is classified as a policy restriction, not a parser error.

V4 recovery reserves part of the existing article budget from early listings and balances up to 16 verification requests across undated structured news sources and explicitly live ordinary maps (advertised preferred roots, latest filenames, current dated partitions, or a date query in the requested period). It only runs when no recent result is observed and access remains allowed. Feed navigation links are excluded. The learned source is explicitly marked as an article-verification route, and coverage remains provisional. Source path or query dates only determine priority, not article publication time.

Warm execution also verifies undated structured candidates. For RSS/Atom/JSON, the original parser identity and explicit pagination behavior are retained instead of disguising the feed as an HTML listing. Sitemap article-verification routes reuse the existing learned HTML extraction path.

V4 diagnostics distinguish date-only publication fields from other unrecognized formats. The bounded `unknown_date_shapes` histogram masks every digit and letter, preserving only separator patterns; it stores no literal timestamps or article text. This helps identify missing precision versus parser defects without treating a date-only value as midnight.
