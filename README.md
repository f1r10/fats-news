# Fast News

## Release status

**Version:** 0.9.0-beta.1

Beta release candidate. All 390 regression tests passed locally.
The offline acceptance matrix matched 1,536 known publication URLs.
Live strict acceptance has not passed.


Fast News discovers publisher-owned news URLs within a requested publication window. It uses robots.txt, declared RSS/Atom/JSON feeds, news sitemaps, bounded sitemap traversal, HTML candidates, and supported WordPress post lists. It stores compact source strategies in SQLite; it does not store article bodies or historical article lists.

## Usage

```sh
uv run fast-news https://example.com --time 24 --json
```

Use `--cold` to ignore a saved strategy without replacing it, `--no-learn` to skip Brain writes, and `--audit` for wider local coverage comparison. Point `FAST_NEWS_BRAIN_DB` at a separate SQLite file when testing. Live scans should only target publishers you are authorized to access and always obey robots and rate limits.

The JSON report contains `status`, `incomplete`, `coverage_status`, article date classifications, errors, and request/byte/time metrics. `coverage_status=unverified` means completeness has not been established; `reference_audit_passed` only refers to a usable bounded reference audit. `complete` means the attempted scan had no recorded truncation; it does **not** prove all publisher articles were found. `resource_limit` (shared safety budget), `source_limit` (bounded source inventory), `pagination_incomplete`, `rate_limited`, `access_denied`, `access_challenge`, `robots_unavailable_or_restricted`, `dns_or_connection_failure`, `timeout`, `extraction_failure`, `unknown_dates`, and `no_recent_observed` describe other observed outcomes. Check `incomplete` and `errors` before using results.

## Resource limits

The shared scan defaults are 500 HTTP requests, 100 MiB decoded response bytes, 120 seconds, and 150 source documents. Configure them with `--max-requests`, `--max-bytes`, `--max-seconds`, and `--max-source-documents`. Concurrency is capped at 30 total and 3 per host. A response is capped at 50 MiB; redirects at five hops; HTML article extraction at 40 requests; advertised feed and HTML pagination at ten next links (`FAST_NEWS_MAX_PAGINATION_DEPTH`). Budget exhaustion keeps already discovered results and marks the report incomplete. The shared byte budget also accounts for decompressed standalone gzip source bodies. A deliberately bounded initial source inventory can save an observed structured-source strategy provisionally, but never a coverage estimate; hard resource exhaustion, access denial and incomplete pagination prevent learning.

## Publication dates and limitations

Only explicit publication fields confirm an article's time. Unknown, conflicting, ambiguous DST, and nonexistent local timestamps remain unconfirmed. Sitemap `lastmod` is a scheduling hint, never a publication timestamp. Timezone and Jalali interpretation may be configured per host with `FAST_NEWS_SITE_TIMEZONES` and `FAST_NEWS_SITE_CALENDARS` JSON mappings. Naive dates remain unknown when no timezone is configured.

HTML pagination follows explicit same-origin `rel=next` links only, with loop detection and shared budgets. Operator-approved external structured feeds and sitemap trees are supported as described below. Bounded advertised RSS-directory discovery and explicit JSON Feed, JSON:API and WordPress pagination are supported. Unknown custom API schemas are not guessed. The observed live benchmark does not establish complete publisher coverage or a passing strict acceptance gate.

## Direct network safety

Live HTTP connections resolve DNS at connection time, reject private, non-global, multicast and ambiguous addresses, and connect to a validated numeric IP while retaining the original hostname for TLS verification and HTTP. The direct transport does not use environment-configured proxies and supports standard HTTP/HTTPS ports 80 and 443. This is a transport-level defense, not an authorization policy or a substitute for network-level egress controls. Injected mock transports are used for offline tests.

## Authorized external structured sources

The default remains same-origin only. `external_source_hints` in JSON (or the CLI hint section) identifies externally hosted sources declared in the publisher's robots sitemap directives and typed homepage feed links. Hints are not permission and are not fetched automatically. A hint may be absent on warm scans because the homepage is not downloaded every time.

After independently verifying the publisher's terms and permission to use a source, supply its exact public HTTPS endpoint(s) via the environment, for example (fictional domains):

```sh
export FAST_NEWS_AUTHORIZED_SOURCES='{"https://publisher.example/":["https://feeds.example.net/news.xml"]}'
uv run fast-news https://publisher.example/ --time 24 --json
```

Keys are exact canonical publisher origins ending in `/`; values are arrays of up to 32 explicitly approved endpoints. Only standard HTTPS ports are accepted. Do not include tokens or private endpoints. Approval covers the structured endpoint and its advertised same-origin redirects, pagination and sitemap children; arbitrary cross-origin redirects are not followed. The external origin must pass its own fresh robots validation on every scan. Article ownership remains restricted to the requested publisher origin. External pages are not used as HTML crawling seeds. Configured roots and learned structured source strategies are stored in Brain, but that stored relationship never authorizes future access by itself. Removing or changing the configuration invalidates the old external strategies for execution and causes rediscovery; a transient access failure retains the previously stored Brain without permitting blocked requests. `authorized_source_unavailable` means the external policy could not be validated.

This mechanism supports RSS, Atom, JSON Feed, news sitemaps and sitemap indexes. Ordinary URL sitemaps without publication timestamps do not imply confirmed news. Advertised official feed directories are traversed within the bounded discovery policy described below. Arbitrary custom public JSON API schemas and full live coverage certification remain limitations.

### Release acceptance and additional source discovery

The engine follows at most two explicitly linked same-origin RSS directories per homepage discovery, up to 32 feed candidates per directory, within the shared source/HTTP/byte/time budgets. Feed-host links discovered there are **hints**, not authorization. To use an external feed, verify permission and configure its exact endpoint with `FAST_NEWS_AUTHORIZED_SOURCES` as above. The directory mechanism does not search arbitrary third-party pages or solve access challenges.

In addition to JSON Feed and WordPress, the parser supports an explicit JSON:API 1.0/1.1 article collection profile: `data` is a list of article resources with string IDs, `attributes.url` is the public article URL, and `attributes.datePublished` or `attributes.date_published` is an explicit publication timestamp. `links.next` (string or link object) advertises the next page. Resource `links.self` is not a public article URL. Unknown API schemas are rejected, not guessed. Subsequent structured pages must keep the same parser, respect scope and redirect safety, and stop at pagination limits. Unordered feeds are not assumed complete merely because one older article is encountered.

Run the deterministic offline acceptance matrix:

```sh
uv run pytest -q -s tests/test_release_acceptance.py
```

It checks exact URL and publication timestamp sets against independently constructed fixtures (including 1,500 recent API articles), COLD / FAST / independent COLD reference, restart persistence and negative access/resource-limit outcomes. Three warm timings are measured without injected network delay. These timings are not a live-network speed guarantee.

Optional live measurement (only after verifying permission and robots/terms for every supplied publisher and any configured external sources):

```sh
uv run python tools/acceptance_live.py --sites https://publisher.example/ --confirm-authorized --output fast_news_live_acceptance.json
```

The live tool has no default targets, uses separate temporary Brain databases, preserves server cooldowns, stops remaining phases after terminal access/resource failures, and does not treat incomplete reference scans as eligible. Its acceptance gate requires all supplied sites to be measurable, each observed-union and bounded-reference recall to be at least 99%, no date conflicts, and median eligible speedup at least 5x. The reference is bounded; even a passing measurement does not prove total publisher coverage. A portal with no confirmed news in the measured window is not a measurable recall case. Do not run against blocked or unauthorized sites.


### Post-live audit safeguards

- RSS 1.0 (RDF) and Atom 0.3 are supported. Atom 0.3 uses `issued`, not `modified` or `created`. RSS 1.0 uses explicit `dcterms:issued`; an ambiguous `dc:date` remains raw evidence and is verified through an authorized article request when the shared article budget permits. Unknown dates remain unconfirmed.
- Dated archive paths (year, month, ISO week, English month names and explicit numeric month/day query parameters) are prioritized by the requested time window. They are **never** publication dates. Optimized initial discovery can provisionally defer older siblings, repeatedly invalid XML families, and sampled large ordinary sitemap series before hard budget exhaustion. Explicit roots and recently modified partitions are protected. Broad reference scans do not apply these deferrals. Such scans remain incomplete; a useful observed strategy can be saved but coverage is unverified.
- Three distinct paths returning HTTP 5xx without Retry-After trigger a per-scan server circuit breaker. No unknown 5xx code is reinterpreted as Cloudflare. `server_unavailable` preserves partial results and prevents Brain learning. Existing challenge, denial and cooldown policies remain enforced.
- Explicit `ItemList` article publication metadata and opaque feed paths inside declared RSS directories are supported. A provisional initial strategy needs a real primary source and confirmed articles; empty failed discoveries do not create a profile.
- JSON output includes diagnostic categories. `provisional_results` is not complete. Live acceptance includes missing/extra URLs, date conflict details and available source-document evidence. The observed acceptance gate is unchanged: all selected sites must be eligible and satisfy the thresholds. The bounded reference does not establish complete publisher coverage.

The heuristics have been exercised in bounded live measurements, but the strict acceptance gate has not passed. No publisher-specific adapter or access bypass is introduced.

### Post-live audit round 5

Optimized discovery gives independent advertised structured roots priority over archive expansion. Discretionary dated old archive requests have a per-task soft byte ceiling at 75% of the shared decoded-byte budget (when the total budget is at least 4 MiB), without changing the hard limit or broad reference policy. Deferrals are provisional, not proof of completeness. Article extraction ranks against actual remaining shared slots, reserving bounded exploration and section diversity. True leaf article pages are not learned as reusable HTML listings. For window-relevant contradictory publication timestamps, up to 10 still-available article slots may be used for exact-URL, explicit publisher metadata corroboration; unresolved contradictions remain unknown. Evidence is transient and kept in the report, not Brain. The live acceptance report includes per-source observations and separately reports resolved conflicts. Its established recall denominator is the union of COLD and REFERENCE, not all publisher content. Live coverage and speed remain to be verified.


### Final engineering round (round 6)

- **Stable multi-source HTML selection:** collect each selected listing and ordinary sitemap before choosing article requests, then share the scan budget fairly, deduplicate normalized URLs, and redistribute slots left unused by short or overlapping queues. The same live cohort uses stable DOM/lastmod ordering in COLD and FAST. A single-source fallback can still use learned URL patterns. HTML coverage remains provisional; a limited set of article requests cannot prove coverage of a 50,000-URL sitemap. No fetched article data is stored in Brain.
- **Current section sitemap families:** after successful news-sitemap observations under a common advertised index, optimized discovery may spend a bounded additional 12 source slots on siblings with the same explicit live-looking filename family (set `FAST_NEWS_LIVE_SIBLING_RESERVE=0` to disable, range 0–24). All requests remain subject to the shared hard request, byte, time and document budgets. Embedded brand/section numbers, such as a label ending in `2030`, are not automatically treated as archive dates. Broad reference discovery retains its explicit source budget.
- **Daily rolling inventories:** retain small known live index parents such as `today`/`yesterday` even when the large historical inventory is deferred; follow their advertised child sources within the existing warm scan budget and learn newly validated children. Partial inventory comparisons do not compare a partial signature to a full one.
- **Publication evidence:** remember only source-level corroboration markers when two structured sources disagree on a current article date, and recheck those sources on warm scans. Exact same-URL article evidence already fetched in the current scan can resolve a known timestamp conflict without another request. A small part of an active HTML cohort budget is reserved for observed unresolved dates. No timestamp tolerance or arbitrary date choice is used.
- **Long idle and recovery:** ordinary recovery uses the optimized archive scheduler. An old strategy is live-revalidated rather than expired or automatically forced into a full broad crawl solely due to age. Explicit `--audit` and the scan-count-based scheduled audit remain broad. Age-only revalidation is not an independent coverage audit. The original learning timestamp is backward-compatible Brain metadata; old profiles without it still load.
- **Release diagnostics:** `tools/acceptance_live.py` reports per-site eligibility and gate-failure reasons, independently configurable bounded REFERENCE limits, atomic JSON report writing, and an optional `--include-confirmed` exact per-phase URL/date export for comparison against a separately obtained publisher reference. `--require-pass` exits with status 2 when the strict observed gate fails. Defaults remain 500 HTTP requests, 100 MiB decoded data, 120 seconds, and 150 source documents per phase; only the REFERENCE phase can be explicitly given larger limits using the reference flags. Do not increase limits without checking publisher authorization and traffic constraints. Cooldowns continue to be honored and stored as operational protection, separate from the temporary benchmark Brain.

Run the complete regression suite and final targeted fixture matrix:

```sh
uv run pytest -q
uv run pytest -q -s tests/test_release_acceptance.py tests/test_final_round6.py
```

The strict gate remains ≥99% observed-union and bounded-reference recall on **every** measurable publisher, all selected publishers eligible, zero conflicts, and median eligible speedup ≥5x. The current implementation is a locally validated bounded discovery engine, not a guarantee of every publisher's full coverage. The round-six live run measured 14 publishers: 3510 of 3511 observed comparison URLs matched (99.9715% weighted observed recall), with 5.0635x median actual-FAST speedup across 12 sites and a median FAST latency of 766.91 ms. Only three sites qualified for strict measurement, with a median eligible speedup of 4.2272x. The strict acceptance gate did not pass. Complete publisher coverage remains unverified. An independent publisher-authorized reference is needed to establish absolute coverage.
