# Alternative source discovery

The normal adaptive publisher engine is unchanged. The CLI and local web interface
also expose three explicit alternative modes. This feature does not bypass
publisher access restrictions, authenticate to paywalled content, or turn a third-party
index timestamp into a publisher publication date.

## Modes

| Option | Behavior | Brain |
| --- | --- | --- |
| No extra option | Approved local feed mapping if configured for the exact origin; otherwise COLD/FAST/RECOVERY | Direct learning only |
| `--direct-only` | Ignore the approved-feed mapping and run the adaptive engine | Existing learning behavior |
| `--feeds-only` | Fetch approved structured feed snapshots; no article pages | Unchanged |
| `--feed URL` | Repeatable explicit HTTPS endpoint for `--feeds-only` | Unchanged |
| `--index-only` | Query independent GDELT metadata; no publisher requests | Unchanged |
| `--index-fallback` | Run direct discovery first; query GDELT only if incomplete or empty | Direct learning only |

The explicit source modes are mutually exclusive. `--feed` requires `--feeds-only`.
`--cold` and `--audit` apply to direct discovery, not index-only or feed-only scans.
No external index is queried by default. Choosing an index mode sends the publisher
hostname and requested time interval to GDELT.

## Official feeds

Only use feeds for which you have permission to access and use the metadata. Feed
mode accepts exact public HTTPS endpoint URLs. It fetches fresh robots rules on
each feed origin, obeys them, and checks standard ports and redirects. A robots
failure, access denial, rate limit or unavailable endpoint is not overridden.
The parser accepts RSS, Atom, JSON Feed, supported JSON article collections and
news sitemaps. Ordinary undated URL sitemaps are not publication feeds. Article
URLs are not requested or followed. Returned links must match the requested
publisher hostname or its narrowly scoped www/apex alias; this filter is not
network authorization for another origin. Publication conflicts remain unknown.

```bash
uv run fast-news https://publisher.example/ --time 24 --feeds-only \
  --feed https://feeds.publisher.example/latest.xml \
  --feed https://feeds.publisher.example/business.xml
```

For the web interface or repeated CLI searches, create the ignored local file
`data/publisher-feeds.json` in the repository root, for example:

```json
{
  "https://publisher.example/": [
    "https://feeds.publisher.example/latest.xml",
    "https://feeds.publisher.example/business.xml"
  ]
}
```

For a configured exact origin, ordinary CLI searches and the web Automatic mode now use these approved feeds without requiring `--feeds-only`. Feed errors are reported without silently switching to direct crawling. Use `--direct-only`, `--cold`, `--audit`, or an explicit index mode to select the original route. This is operator-configured routing, not autonomous Brain learning.

The keys are exact publisher origins. Configure www and non-www keys separately
if both are used as inputs. Set `FAST_NEWS_PUBLISHER_FEEDS_FILE` to change the
configuration path. Up to 32 explicit endpoints per publisher are allowed. The
same CLI resource limits apply to this mode. Feed-only mode does not crawl
pagination or infer article publication times from modification dates. As feeds
may contain only recent headlines, `Incomplete: True` and `Coverage: unverified`
are intentional even when the approved feed snapshots parse successfully.

Useful publisher-maintained catalogues:

- [El País RSS](https://elpais.com/info/rss/)
- [Vedomosti RSS](https://www.vedomosti.ru/info/rss)

Catalogue advertisements are not proof that each endpoint is reachable from your
network or that the publisher's full content is included. Check the source's
usage conditions and choose the exact URLs you are authorized to use.

## Independent GDELT index

[API documentation](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/).
The documented DOC 2.0 ArtList endpoint is queried once per index stage, after
robots validation of the API origin. The query contains the publisher domain,
fixed UTC start/end timestamps, JSON output, newest-first order and at most 250
records. The returned URL and observation timestamp are independently validated.
URLs already confirmed by the direct scan are excluded from fallback results.

```bash
uv run fast-news https://publisher.example/ --time 24 --index-only --json
```

The index stage supports 1–720 hours. It is independently bounded to four HTTP
requests (including robots and any allowed redirects), 2 MiB decoded data and
20 seconds; smaller user-provided request/byte/time limits also apply. When
`--index-fallback` is chosen this is a separate, additional budget after the
normal direct scan. It makes no requests to the returned publisher URLs. A
provider access failure, robots restriction, HTTP 429 or invalid response is
reported explicitly; there is no immediate retry or alternate-provider bypass.

`report.articles` in JSON contains only direct or approved-feed results. The
optional top-level `index` object holds independent results and its own status,
metrics, warnings, `matched_count`, and `capped` indicator. Index rows have
`date_status: INDEX_DISCOVERED`, `seen_at`, and `published_at: null`. `seen_at` is
an index observation timestamp, not proof of when the publisher published the
article. An older publication may have been indexed recently. The provider may
miss stories, lag, cap results at 250, return no results or be inaccessible.
Index lookup does not prove publication-window recall and never updates Brain.

## Web interface

Restart the existing local web service after updating the repository:

```bash
./fast-news-web/start.sh restart
```

Open http://127.0.0.1:8790 and choose **Automatic (default)**, **Direct publisher only**, **Approved feeds only**,
**Publisher + index fallback**, or **Index only** below the search bar. A valid
local approved-feed configuration is required for the approved-feeds option.
Results retain separate confirmed and independently observed labels. Index-only
mode does not initiate a direct publisher scan. The server remains localhost-only.

## Verification

```bash
uv run pytest -q tests/test_alternative_sources.py
uv run pytest -q
```

The new fixtures simulate API and feed responses, cross-domain links, timestamp
conflicts, caps, robots denial, redirects, rate limits, output separation and
web integration. They do not prove that a live provider is accessible or that
any publisher's entire news inventory is covered. No live acceptance thresholds
were changed.
