# Configured JSON news sources

Fast News can read an operator-configured JSON article collection without a
publisher-specific Python adapter. This is independent of its existing
adaptive publisher engine and built-in JSON Feed / JSON:API / WordPress parsers.

Use a documented, authorized public HTTPS endpoint. Verify the meanings of
its fields: `published_path` must identify the actual publisher publication
time, not an update, crawl, index, creation or modification time. A profile
is not an authorization grant and does not change robots enforcement.

## Configure a source

Create `data/publisher-json-sources.json` (local and ignored by Git):

```json
{
  "https://publisher.example/": [
    {
      "url": "https://publisher.example/api/latest",
      "items_path": ["collection"],
      "url_path": ["link"],
      "published_path": ["dates", "firstPublished"],
      "title_path": ["title"],
      "timestamp_unit": "text"
    }
  ]
}
```

This fictional example describes a response of this shape:

```json
{
  "collection": [
    {
      "link": "/news/example",
      "dates": {"firstPublished": "2026-12-05T18:00:00Z"},
      "title": "Example headline"
    }
  ]
}
```

Field paths are arrays of exact object keys; `items_path: []` means the root
itself is an array. `title_path` is optional. `timestamp_unit` defaults to
`text`, which requires a timezone-aware explicit publication timestamp.
For documented numeric Unix publication timestamps, select `seconds` or
`milliseconds` explicitly. Units and timezones are never guessed. Missing,
ambiguous, conflicting and invalid publication times remain unconfirmed.

Use an exact input origin as the mapping key. Configure `www` and non-`www`
keys separately if you use both. Set `FAST_NEWS_PUBLISHER_JSON_FILE` to select
another local mapping file. Feed mappings in `data/publisher-feeds.json` may
coexist; the two sets of approved structured sources share one scan budget.

## Normal usage

```bash
uv run fast-news https://publisher.example/ --time 24
uv run fast-news https://publisher.example/ --time 24 --json
```

The web interface's Automatic mode uses the same local configuration.
Use `--direct-only`, `--cold` or `--audit` to run the original adaptive
engine without configured JSON lists. Explicit `--feeds-only` and index
options retain their previous meanings.

## Semantics and limitations

- Mode remains `FEEDS` for configured structured snapshots, including JSON.
- JSON-list results carry `discovery_method=configured_json_list` and the
  configured field name in `metadata.publication_field`.
- Only returned publisher URLs (exact hostname or its www alias) survive
  the ownership filter. Links are not fetched. Same-origin redirects and
  fresh per-origin robots checks remain enforced by the existing client.
- At most 32 combined endpoints, 2,000 rows per JSON snapshot, 256 KiB for
  the configuration file, and the existing shared scan budgets apply.
- No arbitrary custom API schemas are guessed. No pagination, credentials,
  hidden endpoint discovery, browser automation, or challenge bypass is added.
- The report is always incomplete and coverage unverified: the source may
  provide a limited or biased snapshot. It is not proof of total site coverage.
- The operator's configuration persists on disk, but the Brain is unchanged.
  This is explicit source routing, not autonomous JSON schema learning.
- No automatic fallback occurs after an unavailable configured endpoint.

## Tests

```bash
uv run pytest -q tests/test_structured_lists.py tests/test_alternative_sources.py
```

Fixtures check field mapping, timezone and unit handling, conflicting
publication evidence, URL scope and malformed URLs, request limits, denial
and robots behavior, and CLI routing. Tests do not query publishers.
