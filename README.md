# Fast News

**Adaptive news URL discovery with persistent source intelligence.**

![Python](https://img.shields.io/badge/Python-3.13%2B-blue) ![Release](https://img.shields.io/badge/version-0.9.0b1-orange) ![Storage](https://img.shields.io/badge/Brain-SQLite-blue)

Fast News is a local command-line tool that discovers recently published news URLs from a publisher's website. Give it a website and a publication window; it discovers suitable sources, verifies publication dates, removes duplicate URLs and learns which sources are useful for future scans.

Unlike a conventional crawler, Fast News does not need to explore the entire website on every run. Its persistent SQLite **Brain** stores source strategies rather than cached news articles. Subsequent scans can reuse those strategies while retrieving fresh information.

**Status:** beta (`0.9.0b1`). No paid API, GPU, external AI service or database server is required. Coverage and speed depend on the publisher. The strict live acceptance gate has not passed.

## Alternative sources for difficult publishers

Operator-configured JSON article collections are also supported. See [Configured JSON sources](docs/configured-json-sources.md) for field mapping, standard CLI and web usage, and the limitations.

Direct discovery remains the default for unconfigured publishers. An exact-origin
entry in `data/publisher-feeds.json` routes ordinary CLI and web searches to the
explicitly approved feeds; use `--direct-only` to run the original adaptive engine.
For publishers with incomplete direct results,
Fast News also supports explicit official-feed snapshots and an optional independent
GDELT DOC 2.0 search index. No extra dependencies or API keys are required for these
modes. Use the same options through the CLI or the web interface's **Search source** selector.

```bash
# Approved official feeds only (no article-page crawling)
uv run fast-news https://publisher.example/ --time 24 --feeds-only \
    --feed https://feeds.publisher.example/latest.xml

# Independent index only (no publisher requests)
uv run fast-news https://publisher.example/ --time 24 --index-only

# Direct scan first, independent index only if incomplete or empty
uv run fast-news https://publisher.example/ --time 24 --index-fallback
```

Index results are separately labelled `INDEX_DISCOVERED`, with `seen_at` rather than
`published_at`. They are not confirmed publications and do not enter Brain or the
strict acceptance metrics. For browser-based approved-feed searches, configure
`data/publisher-feeds.json` locally. See [alternative source documentation](docs/alternative-sources.md)
for exact configuration, resource limits, access rules, and interpretation.

## Quick start

### Requirements

- Python 3.13 or newer
- Git
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Internet access for live discovery

### Installation

Install uv using the instructions for your operating system if it is not already installed. On Linux and macOS, the official installer is:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Open a new terminal if necessary, then install the project:

```bash
git clone https://github.com/f1r10/fats-news.git
cd fats-news
uv python install 3.13
uv sync --locked
uv run fast-news --help
```

The repository/package name is `fats-news`; the executable is `fast-news`. Run the following examples from the project directory. Replace the illustrative publisher URL with a website you are authorized to scan.

### Lightweight advertised feed snapshots

For publishers with many advertised RSS categories, use:

```bash
uv run fast-news https://publisher.example/ --time 24 --feed-directory
```

This reads at most 32 same-origin advertised feeds without crawling articles or expanding sitemaps. Results remain coverage-unverified, and a publisher access restriction stops additional requests while preserving already received results. Use only with permitted publisher access. During explicit single-site training, add `--include-results` to include the current confirmed reference URLs in the JSON output even when training is interrupted. They are not persisted in Brain.

### Standard usage

```bash
uv run fast-news https://publisher.example/ --time 24
```

This searches for news published in the preceding 24 hours. The default window is also 24 hours, so the shorter command is equivalent:

```bash
uv run fast-news https://publisher.example/
```

Run the same command again to benefit from the learned strategy. No separate training command is necessary. A successful discovery may save a profile automatically; an unsuccessful or incomplete scan may not.

### Explicit site learning (release candidate)

For repeated monitoring, train once, then use ordinary scans without broad rediscovery:

```bash
uv run fast-news site-learn https://publisher.example/ --deep --windows 1,24,72 --confirm-authorized --accept-provisional
uv run fast-news https://publisher.example/ --time 24
uv run fast-news site-learn --inventory
```

For a list of authorized publishers, put one origin per line in domains.txt:

```bash
uv run fast-news site-learn --domains-file domains.txt --workers 3 --deep --windows 1,24,72 --confirm-authorized --accept-provisional --summary
uv run fast-news site-learn --domains-file domains.txt --workers 3 --refresh --windows 1,24,72 --confirm-authorized --summary
```

An active provisional plan matches an observed reference, not necessarily all published news. Partial plans are labelled incomplete. Transient learning errors retain earlier plans; every execution checks current publisher policy. Short-lived metadata is stored separately from the strategy DB and can be disabled with FAST_NEWS_DISABLE_METADATA_CACHE=1. No paid APIs are required.

Independent release acceptance (exit 2 if any requested window fails):

```bash
uv run python tools/site_learn_acceptance.py --domains-file domains.txt --windows 1,24,72 --confirm-authorized
```

The gate requires a usable independent reference, at least 99% observed recall, no date conflicts, a healthy temporal horizon, and the configured latency/request budgets. It deliberately fails incomplete references rather than certifying them. See [SITE-LEARN](docs/site-learn.md).

### Common commands

| Task | Command |
| --- | --- |
| Last hour | `uv run fast-news https://publisher.example/ --time 1` |
| Last six hours | `uv run fast-news https://publisher.example/ --time 6` |
| Last two days | `uv run fast-news https://publisher.example/ --time 48` |
| Last three days | `uv run fast-news https://publisher.example/ --time 72` |
| Last seven days | `uv run fast-news https://publisher.example/ --time 168` |
| Display ten confirmed articles | `uv run fast-news https://publisher.example/ --limit 10` |
| Scan without replacing the saved strategy | `uv run fast-news https://publisher.example/ --cold` |
| Reuse Brain without updating its strategy | `uv run fast-news https://publisher.example/ --no-learn` |
| Run a wider coverage comparison | `uv run fast-news https://publisher.example/ --audit` |
| Inspect Brain | `uv run fast-news --brain-stats` |
| Display all options | `uv run fast-news --help` |

### Save results

Human-readable report:

```bash
uv run fast-news https://publisher.example/ --time 24 > news.txt
```

Machine-readable report:

```bash
uv run fast-news https://publisher.example/ --time 24 --json > news.json
```

Extract confirmed URLs from an existing JSON report (Python, no additional package required):

```bash
uv run python - <<'PY'
import json
from pathlib import Path
report = json.loads(Path('news.json').read_text())['report']
for article in report['articles']:
    if article.get('date_status') == 'CONFIRMED':
        print(article['url'])
PY
```

Inspect `status`, `incomplete`, `coverage_status` and `errors` before relying on the results. Omit `--limit` when exporting a complete observed result set.

## How it works

```mermaid
flowchart TD
    A[Publisher URL + time window] --> B[Brain lookup and policy validation]
    B --> C{Usable strategy?}
    C -->|No| D[COLD discovery]
    C -->|Yes| E[FAST source reuse]
    E --> F{Recovery needed?}
    F -->|Yes| G[Bounded rediscovery]
    F -->|No| H[Parse live sources]
    D --> H
    G --> H
    H --> I[Normalize URLs and verify publication evidence]
    I --> J[Deduplicate and classify by time window]
    J --> K[Report URLs, dates and diagnostics]
    J --> L[Update eligible source strategy]
    L --> B2[(SQLite Brain)]
```

- **COLD:** discover sources from robots directives, homepage declarations, structured feeds, sitemap indexes and bounded HTML exploration.
- **FAST:** reuse learned primary sources, revalidate relevant inventories and fetch fresh source documents.
- **RECOVERY:** rediscover sources when an existing strategy is no longer sufficient or usable.
- **Audit:** compare against a wider bounded discovery scan; this is not an exhaustive independent publisher inventory.

The engine uses asynchronous HTTP requests, shared resource budgets, temporal archive prioritization, deduplication and deterministic candidate selection across selected HTML sources. Small rolling sitemap indexes may be checked even when large historical inventories are deferred.

### Supported sources

| Source | Support |
| --- | --- |
| RSS | RSS 2.0 and RSS 1.0/RDF |
| Atom | Atom 1.0 and Atom 0.3 |
| XML sitemaps | News sitemaps, ordinary URL sitemaps, sitemap indexes and gzip |
| JSON | JSON Feed and an explicit JSON:API article collection profile |
| WordPress | Supported public post-list interfaces |
| HTML | Bounded listing discovery, article metadata and explicit same-origin pagination |
| Feed directories | Bounded, explicitly linked same-origin RSS directories |
| External structured sources | Exact, operator-authorized HTTPS endpoints only |

Ordinary sitemap `lastmod` is a discovery hint, not proof of publication time. Unknown custom API schemas are not guessed. The tool does not solve access challenges or bypass authentication.

## CLI reference

```text
fast-news [url] [--time HOURS] [--audit] [--cold] [--no-learn]
          [--brain-stats] [--json] [--limit LIMIT]
          [--max-requests MAX_REQUESTS] [--max-bytes MAX_BYTES]
          [--max-seconds MAX_SECONDS]
          [--max-source-documents MAX_SOURCE_DOCUMENTS]
```

| Argument | Default | Meaning and effect |
| --- | --- | --- |
| `url` | Required for scanning | Target publisher URL; not required for Brain statistics. |
| `--time`, `--hours` | 24 | Positive integer publication window in hours. Increasing it can require additional sources/pages. |
| `--cold` | Off | Ignore the learned strategy without overwriting it. Usually more expensive than a warm scan. |
| `--audit` | Off | Request a wider bounded comparison. Increases work and may expose missing results. |
| `--no-learn` | Off | Do not update the learned strategy. Useful for repeatable measurements; operational cooldown protections still apply. |
| `--brain-stats` | Off | Show database statistics instead of scanning. Combine with `--json` for machine-readable statistics. |
| `--json` | Off | Emit a structured JSON report instead of the terminal report. |
| `--limit N` | No limit | Limit output articles, not discovery. Text output limits confirmed articles; JSON limits the report's article array. Zero is valid. |
| `--max-requests N` | 500 | Shared HTTP request budget per scan. Higher values allow more requests but may increase load. |
| `--max-bytes N` | 104857600 | Shared decoded response byte budget (100 MiB). Not a RAM limit. |
| `--max-seconds N` | 120 | Shared elapsed-time budget in seconds. A scan may finish earlier. |
| `--max-source-documents N` | 150 | Shared source-document budget. Higher values allow wider source exploration. |
| `-h`, `--help` | — | Display command help. |

All resource limits must be positive. Discovery is bounded by the first applicable exhausted budget, not by the largest configured value. Increasing limits does not guarantee additional valid news or full coverage.

### Resource profiles

For standard use, leave the defaults unchanged. For a smaller diagnostic scan:

```bash
uv run fast-news https://publisher.example/ --time 24 \
  --max-requests 80 --max-bytes 52428800 \
  --max-seconds 45 --max-source-documents 40
```

A smaller budget may reduce completeness. For an authorized wider scan, increase only the limit shown to be restrictive in diagnostics. Respect publisher traffic constraints and cooldowns.

| Internal safeguard | Default |
| --- | ---: |
| Global concurrent HTTP requests | 30 |
| Concurrent requests per host | 3 |
| Individual response limit | 50 MiB |
| Redirect hops | 5 |
| HTML article verification requests | 40 |
| Advertised pagination depth | 10 |

## Persistent Brain

The default database is `data/brain.sqlite3` relative to the project working directory. Keep the same database and working directory across runs to preserve learned strategies.

```bash
uv run fast-news --brain-stats
uv run fast-news --brain-stats --json
```

Brain stores source profiles, source-level aggregate observations, inventory relationships and corroboration markers. It does not cache article bodies or historical article lists. Profiles are limited to 10 MiB and 1,024 strategy sources per site by default. Long inactivity does not by itself delete the strategy; it is revalidated against live sources. A broader time window or changed source structure can require additional discovery.

Use a separate database for experiments:

```bash
FAST_NEWS_BRAIN_DB="$PWD/data/experiment.sqlite3" \
  uv run fast-news https://publisher.example/ --time 24
```

Use SQLite's backup API to back up an active database consistently. Do not commit runtime databases or private configuration to Git.

## Configuration and advanced sources

| Environment variable | Purpose |
| --- | --- |
| `FAST_NEWS_BRAIN_DB` | Select a separate SQLite database path. |
| `FAST_NEWS_MAX_PAGINATION_DEPTH` | Change the advertised pagination depth limit (default 10). |
| `FAST_NEWS_LIVE_SIBLING_RESERVE` | Additional optimized discovery slots for observed live sitemap families; default 12, range 0–24. Zero disables the reserve. |
| `FAST_NEWS_SITE_TIMEZONES` | JSON mapping of hosts to explicitly configured time zones. |
| `FAST_NEWS_SITE_CALENDARS` | JSON mapping for per-host calendar interpretation, including Jalali where configured. |
| `FAST_NEWS_AUTHORIZED_SOURCES` | JSON mapping of publisher origins to explicitly authorized external structured HTTPS endpoints. |

For example, configure a publisher's known time zone rather than guessing it from the domain:

```bash
export FAST_NEWS_SITE_TIMEZONES='{"publisher.example":"Asia/Baku"}'
```

External feeds are not fetched automatically simply because a publisher advertises them. After verifying authorization, configure exact endpoints:

```bash
export FAST_NEWS_AUTHORIZED_SOURCES='{"https://publisher.example/":["https://feeds.example.net/news.xml"]}'
uv run fast-news https://publisher.example/ --time 24 --json
```

Keys are canonical publisher origins ending in `/`. Each may specify up to 32 external HTTPS roots. The external origin must pass its own robots validation. Article ownership remains restricted to the publisher origin. Removing authorization invalidates the corresponding learned external strategy for execution. Never put tokens or private endpoints in these settings.

The JSON:API adapter expects a `data` array of article resources with string IDs, `attributes.url`, and explicit `attributes.datePublished` or `attributes.date_published`. Pagination uses `links.next`. Resource `links.self` is not an article URL.

## Understanding results

The text report includes mode, status, time window, result counts, performance metrics, Brain revision and learning status, warnings, and confirmed URLs. JSON provides the structured scan result, including diagnostics and available audit evidence.

| Date classification | Meaning |
| --- | --- |
| `CONFIRMED` | Explicit publication evidence places the article inside the requested window. |
| `UNKNOWN_DATE` | Publication time is missing, ambiguous or unresolved. |
| `OUT_OF_RANGE` | Known publication time is older than the requested window. |
| `FUTURE_DATE` | Publication time is later than the scan reference time. |

Naive timestamps without an explicitly configured timezone, ambiguous/nonexistent DST times and unresolved contradictory publication evidence remain unconfirmed. Updated dates and sitemap `lastmod` do not substitute for publication dates. Conflicts may be corroborated using explicit same-article publisher metadata within the existing request budget.

### Scan status and troubleshooting

| Status | Meaning / action |
| --- | --- |
| `complete` | No recorded truncation of the attempted scan; not proof of complete publisher coverage. |
| `provisional_results` | Useful results with unresolved coverage limitations; inspect warnings. |
| `source_limit` | Bounded source inventory; inspect source discovery before considering wider limits. |
| `resource_limit` | Shared budget exhausted; partial results may remain available. |
| `pagination_incomplete` | Advertised pagination could not be completed. |
| `unknown_dates` | Publication evidence is insufficient. |
| `no_recent_observed` | No recent confirmed news was observed; not proof that none exists. |
| `extraction_failure` | Some source documents or article metadata could not be extracted. |
| `rate_limited` | Respect server cooldown; do not immediately retry. |
| `access_denied`, `access_challenge` | Stop; do not bypass the restriction. |
| `robots_unavailable_or_restricted` | Robots policy could not be validated or restricts access. |
| `authorized_source_unavailable` | External source policy could not be validated. |
| `server_unavailable` | Server failure protection activated. |
| `dns_or_connection_failure`, `timeout` | Network or elapsed-time failure; check connectivity and server availability. |

`coverage_status=unverified` means coverage has not been established. `reference_audit_passed` refers only to a usable bounded reference audit. A successful CLI exit is not necessarily a complete scan or a saved Brain strategy.

## Validation and benchmark results

Local validation for the beta: **390 regression tests passed**, 25 targeted tests passed, and 1,536/1,536 known offline URLs matched. The targeted tests overlap the full regression suite; they are not 25 additional unique tests.

Final live benchmark (5 December 2026, 24-hour window):

| Metric | Result |
| --- | ---: |
| Publishers | 14 |
| Observed comparison URLs matched | 3,510 / 3,511 |
| Weighted observed-union recall | 99.9715% |
| Actual FAST scans with news | 12 / 14 |
| Median actual FAST speedup | 5.0635x |
| Median actual FAST latency | 766.91 ms |
| Strict-eligible publishers | 3 / 14 |
| Median strict-eligible speedup | 4.2272x |
| Observed-union publication conflicts | 1 |
| Baseline publication conflicts | 2 |
| Strict acceptance | Not passed |
| Complete publisher coverage | Unverified |

These are measured results for a particular bounded benchmark, not guaranteed performance or absolute recall. The observed denominator is the union of COLD and REFERENCE confirmed URLs, not every article published. Some publishers required recovery or produced incomplete results. Offline timing excludes live-network latency.

### Run tests and build

```bash
uv sync --locked
uv run pytest -q
uv run pytest -q -s tests/test_release_acceptance.py tests/test_final_round6.py
uv build
```

### Optional live acceptance

Only scan publishers for which you have verified authorization and traffic constraints. This tool uses separate temporary Brain databases, preserves operational cooldowns and performs COLD, FAST and bounded REFERENCE phases.

```bash
uv run python tools/acceptance_live.py \
  --sites https://publisher.example/ \
  --confirm-authorized --hours 24 \
  --cold-budget 60 --reference-budget 160 \
  --reference-max-requests 220 \
  --reference-max-bytes 268435456 \
  --reference-max-seconds 180 \
  --reference-max-source-documents 160 \
  --pause 15 --include-confirmed --require-pass \
  --output fast_news_live_acceptance.json
```

| Benchmark option | Effect |
| --- | --- |
| `--sites` | Explicit authorized HTTPS publisher origins; no default list. |
| `--confirm-authorized` | Operator attestation of access authorization. |
| `--hours` | Shared publication window for comparison. |
| `--cold-budget` | Initial source-discovery budget. |
| `--reference-budget` | Wider reference discovery budget. |
| `--reference-max-requests` | Reference-only HTTP budget. |
| `--reference-max-bytes` | Reference-only decoded byte budget. |
| `--reference-max-seconds` | Reference-only elapsed-time budget. |
| `--reference-max-source-documents` | Reference-only source-document budget. |
| `--pause` | Seconds between phases of the same publisher, not between every HTTP request. |
| `--include-confirmed` | Export exact per-phase URL/date maps to the report, not Brain. |
| `--require-pass` | Exit with code 2 if strict acceptance fails. |
| `--output` | JSON report destination. |

Strict acceptance requires all selected sites to be eligible, at least 99% observed-union and bounded-reference recall per site, zero publication conflicts and median eligible speedup of at least 5x. The example uses larger reference budgets for diagnostic comparison; they are not recommended daily-use defaults.

## Security, limitations and responsible use

Fast News validates DNS/IP destinations, rejects non-global addresses, retains TLS hostname verification, restricts redirects and enforces shared budgets. Direct HTTP transport does not use environment-configured proxies. These application-level controls are not a substitute for isolated execution and egress policies. Use only authorized public sources; respect publisher terms, robots directives and rate limits. See [SECURITY.md](SECURITY.md).

Fast News is a URL discovery engine, not a complete web index, paywall bypass or article-content archive. Custom API formats, JavaScript-only listings, unavailable publishers, inaccurate dates and finite resource limits can prevent full discovery. No domain-independent completeness or latency guarantee is made.

## Project information

- Repository: [f1r10/fats-news](https://github.com/f1r10/fats-news)
- Release history: [CHANGELOG.md](CHANGELOG.md)
- Security: [SECURITY.md](SECURITY.md)
- License: no license has been declared in the repository at the time of this documentation. Public visibility does not itself grant an open-source license.


## Web interface

Fast News includes a lightweight Google-style browser interface.

### Installation

```bash
git clone https://github.com/f1r10/fats-news.git
cd fats-news
uv python install 3.13
uv sync --locked
```

### Start the web interface

```bash
./fast-news-web/start.sh start
```

Open **http://127.0.0.1:8790**.

Enter a news website URL, select a publication window,
and click **Search News**.

### Features

- Minimalist Google-style search interface.
- Publication windows from 1 hour to 30 days.
- Clickable article titles and URLs.
- Publication timestamps.
- Newest confirmed results first.
- Results displayed in batches of 30.
- Scan duration and discovery mode.
- Brain learning status.
- Scan diagnostics and incomplete-result warnings.
- Responsive layout.
- No separate database or additional web dependencies.

### Service management

| Command | Description |
| --- | --- |
| `./fast-news-web/start.sh` | Interactive menu |
| `./fast-news-web/start.sh start` | Start |
| `./fast-news-web/start.sh stop` | Stop |
| `./fast-news-web/start.sh restart` | Restart |
| `./fast-news-web/start.sh status` | Status |
| `./fast-news-web/start.sh logs` | View logs |

### Custom port

```bash
FAST_NEWS_WEB_PORT=8791 ./fast-news-web/start.sh start
```

Use the same port configuration for subsequent management commands.

### Shared persistent Brain

The CLI and web interface use the same SQLite Brain:

`data/brain.sqlite3`

Strategies learned through either interface are available to the other.
The web interface does not create a separate article database.

### Architecture

```mermaid
flowchart TD
    A[Web Browser] --> B[Fast News Web]
    B --> C[Fast News CLI]
    D[Terminal] --> C
    C --> E[Discovery Engine]
    E <--> F[SQLite Brain]
    E --> G[Publisher Sources]
    G --> E
```

The web service is local-only and supports one active scan at a time.
Publisher access policies and engine resource limits remain active.
Confirmed results do not guarantee complete publisher coverage.

See [Web component documentation](fast-news-web/README.md).
